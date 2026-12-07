"""
Ephemeral sandboxed runners for ReviewMesh static analysis.

Supports:
  1. ``DockerSandboxRunner`` (local docker-compose): runs ``reviewmesh-analyzer``
     with ``network_mode="none"``, ``read_only=True``, CPU/RAM limits,
     ``cap_drop=["ALL"]``, ``no-new-privileges``, and a read-only ``/workspace``
     bind mount.
  2. ``KubernetesSandboxRunner`` (M3): creates a read-only ``ConfigMap`` of
     target files and an ephemeral ``batch/v1`` ``Job`` with
     ``runAsNonRoot: true``, ``readOnlyRootFilesystem: true``,
     ``allowPrivilegeEscalation: false``, ``activeDeadlineSeconds: 60``,
     ``ttlSecondsAfterFinished: 60``, and zero network egress.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, cast
from uuid import uuid4

import httpx
from shared.logging import get_logger

from .config import AnalysisSettings

logger = get_logger(__name__)


def sanitize_rel_path(raw_path: str) -> str:
    """Validate and normalize a repo-relative POSIX path against traversal."""
    normalized = raw_path.replace("\\", "/").lstrip("/")
    pure = PurePosixPath(normalized)
    if not normalized or pure.is_absolute() or ".." in pure.parts:
        raise ValueError(f"Unsafe target file path: {raw_path!r}")
    return pure.as_posix()


async def fetch_target_files(
    *,
    files: list[str] | dict[str, str],
    repo: str | None,
    ref: str | None,
    mcp_repo_reader_url: str | None,
    installation_id: int | None = None,
) -> dict[str, str]:
    """
    Collect scoped target file contents without executing any repo code.

    If ``files`` is already a ``{path: content}`` mapping, paths are sanitized
    and returned directly. If ``files`` is a list of paths, each file is fetched
    via ``mcp-repo-reader``.
    """
    if isinstance(files, dict):
        return {sanitize_rel_path(k): v for k, v in files.items()}

    if not files:
        return {}
    if not mcp_repo_reader_url or not repo or not ref:
        raise ValueError(
            "mcp_repo_reader_url, repo, and ref are required when files are passed as path list"
        )

    base_url = mcp_repo_reader_url.rstrip("/")
    collected: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=10.0) as client:
        for raw_path in files:
            safe_path = sanitize_rel_path(raw_path)
            payload: dict[str, Any] = {"repo": repo, "ref": ref, "path": safe_path}
            if installation_id is not None:
                payload["installation_id"] = installation_id
            resp = await client.post(
                f"{base_url}/tools/read_file",
                json=payload,
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            content = resp.json().get("content")
            if isinstance(content, str):
                collected[safe_path] = content
    return collected


class DockerSandboxRunner:
    """Run the offline analyzer image in an isolated ephemeral Docker container."""

    def __init__(self, settings: AnalysisSettings) -> None:
        self._settings = settings

    async def run(
        self, *, analyzers: list[str], target_files: dict[str, str]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._run_sync, analyzers=analyzers, target_files=target_files
        )

    def _resolve_shared_volume(self, client: Any, shared_dir: str) -> str | None:
        try:
            self_container = client.containers.get(socket.gethostname())
            for mount in self_container.attrs.get("Mounts") or []:
                if mount.get("Destination") == shared_dir:
                    return str(mount.get("Name") or mount.get("Source") or "")
        except Exception as exc:
            logger.debug(
                "Could not inspect self mounts for sandbox volume", error=str(exc)
            )
        return None

    def _run_sync(
        self, *, analyzers: list[str], target_files: dict[str, str]
    ) -> dict[str, Any]:
        import docker  # type: ignore[import-untyped]  # lazy import so K8s-only envs don't require daemon

        client = docker.from_env()
        shared_dir = self._settings.sandbox_shared_dir
        shared_vol = (
            self._resolve_shared_volume(client, shared_dir) if shared_dir else None
        )

        if shared_dir and shared_vol:
            run_id = f"run-{uuid4().hex}"
            root = Path(shared_dir) / run_id
            root.mkdir(parents=True, exist_ok=True)
            container_target = f"/sandbox/{run_id}"
            volume_spec = {shared_vol: {"bind": "/sandbox", "mode": "ro"}}
            cleanup_fn = lambda: shutil.rmtree(root, ignore_errors=True)
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="reviewmesh-sandbox-")
            root = Path(tmp_ctx.name)
            container_target = "/workspace"
            volume_spec = {str(root): {"bind": "/workspace", "mode": "ro"}}
            cleanup_fn = tmp_ctx.cleanup

        try:
            for rel_path, content in target_files.items():
                dest = root / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            container = client.containers.run(
                image=self._settings.analyzer_image,
                command=[
                    "--analyzers",
                    ",".join(analyzers),
                    "--target",
                    container_target,
                ],
                detach=True,
                network_mode="none",
                read_only=True,
                user="10001:10001",
                mem_limit=self._settings.sandbox_memory_limit,
                nano_cpus=self._settings.sandbox_nano_cpus,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                tmpfs={"/tmp": "rw,noexec,nosuid,size=128m"},
                volumes=volume_spec,
            )
            try:
                wait_result = container.wait(
                    timeout=self._settings.sandbox_timeout_seconds
                )
                status_code = wait_result.get("StatusCode", 1)
                raw_stdout = container.logs(stdout=True, stderr=False).decode(
                    "utf-8", errors="replace"
                )
                if status_code != 0 and not raw_stdout.strip():
                    raw_stderr = container.logs(stdout=False, stderr=True).decode(
                        "utf-8", errors="replace"
                    )
                    raise RuntimeError(
                        f"Analyzer container exited {status_code}: {raw_stderr[:500]}"
                    )
                return dict(json.loads(raw_stdout))
            finally:
                try:
                    container.remove(force=True)
                except Exception as exc:  # pragma: no cover
                    logger.warning("Failed removing sandbox container", error=str(exc))
        finally:
            cleanup_fn()


def build_k8s_job_manifest(
    *,
    job_name: str,
    configmap_name: str,
    analyzers: list[str],
    settings: AnalysisSettings,
) -> dict[str, Any]:
    """
    Build the hardened ``batch/v1`` ``Job`` manifest for M3 Kubernetes runs.

    Enforces ``runAsNonRoot: true``, ``runAsUser: 10001``,
    ``readOnlyRootFilesystem: true``, ``allowPrivilegeEscalation: false``,
    ``activeDeadlineSeconds: 60``, ``ttlSecondsAfterFinished: 60``, and zero
    network egress.
    """
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": settings.k8s_namespace,
            "labels": {
                "app.kubernetes.io/name": "reviewmesh-analyzer",
                "network-egress": "none",
            },
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": settings.sandbox_timeout_seconds,
            "ttlSecondsAfterFinished": 60,
            "template": {
                "metadata": {
                    "labels": {
                        "app.kubernetes.io/name": "reviewmesh-analyzer",
                        "network-egress": "none",
                    }
                },
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 10001,
                        "runAsGroup": 10001,
                        "fsGroup": 10001,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [
                        {
                            "name": "analyzer",
                            "image": settings.analyzer_image,
                            "args": [
                                "--analyzers",
                                ",".join(analyzers),
                                "--target",
                                "/workspace",
                            ],
                            "securityContext": {
                                "runAsNonRoot": True,
                                "runAsUser": 10001,
                                "readOnlyRootFilesystem": True,
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                            },
                            "resources": {
                                "limits": {
                                    "cpu": "1",
                                    "memory": settings.sandbox_memory_limit,
                                },
                                "requests": {
                                    "cpu": "250m",
                                    "memory": "128Mi",
                                },
                            },
                            "volumeMounts": [
                                {
                                    "name": "workspace",
                                    "mountPath": "/workspace",
                                    "readOnly": True,
                                },
                                {
                                    "name": "tmp",
                                    "mountPath": "/tmp",
                                },
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "workspace",
                            "configMap": {"name": configmap_name},
                        },
                        {
                            "name": "tmp",
                            "emptyDir": {"medium": "Memory", "sizeLimit": "128Mi"},
                        },
                    ],
                },
            },
        },
    }


class KubernetesSandboxRunner:
    """Run the offline analyzer image as a hardened ephemeral Kubernetes Job."""

    def __init__(self, settings: AnalysisSettings) -> None:
        self._settings = settings

    async def run(
        self, *, analyzers: list[str], target_files: dict[str, str]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._run_sync, analyzers=analyzers, target_files=target_files
        )

    def _run_sync(
        self, *, analyzers: list[str], target_files: dict[str, str]
    ) -> dict[str, Any]:
        from kubernetes import client, config, watch

        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()

        core_api = client.CoreV1Api()
        batch_api = client.BatchV1Api()
        suffix = uuid4().hex[:10]
        cm_name = f"reviewmesh-files-{suffix}"
        job_name = f"reviewmesh-analyze-{suffix}"
        ns = self._settings.k8s_namespace

        # Flatten relative paths into ConfigMap keys while preserving mount path via items
        cm_data: dict[str, str] = {}
        cm_items: list[dict[str, str]] = []
        for idx, (rel_path, content) in enumerate(target_files.items()):
            key = f"f{idx}"
            cm_data[key] = content
            cm_items.append({"key": key, "path": rel_path})

        core_api.create_namespaced_config_map(
            namespace=ns,
            body=client.V1ConfigMap(
                metadata=client.V1ObjectMeta(name=cm_name),
                data=cm_data,
            ),
        )
        try:
            manifest = build_k8s_job_manifest(
                job_name=job_name,
                configmap_name=cm_name,
                analyzers=analyzers,
                settings=self._settings,
            )
            if cm_items:
                manifest["spec"]["template"]["spec"]["volumes"][0]["configMap"][
                    "items"
                ] = cm_items
            batch_api.create_namespaced_job(namespace=ns, body=cast(Any, manifest))

            w = watch.Watch()
            for event in w.stream(
                batch_api.list_namespaced_job,
                namespace=ns,
                field_selector=f"metadata.name={job_name}",
                timeout_seconds=self._settings.sandbox_timeout_seconds + 10,
            ):
                if not isinstance(event, dict):
                    continue
                job_obj = event["object"]
                if job_obj.status.succeeded or job_obj.status.failed:
                    w.stop()
                    break

            pods = core_api.list_namespaced_pod(
                namespace=ns, label_selector=f"job-name={job_name}"
            ).items
            if not pods or pods[0].metadata is None or not pods[0].metadata.name:
                raise RuntimeError(f"No pod found for K8s job {job_name}")
            pod_name = pods[0].metadata.name
            logs = core_api.read_namespaced_pod_log(name=pod_name, namespace=ns)
            return dict(json.loads(logs))
        finally:
            try:
                core_api.delete_namespaced_config_map(name=cm_name, namespace=ns)
            except Exception:  # pragma: no cover
                pass
