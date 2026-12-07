import pluginSecurity from "/usr/local/lib/node_modules/eslint-plugin-security/index.js";

export default [
  pluginSecurity.configs.recommended,
  {
    files: ["**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs", "**/*.ts", "**/*.tsx"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
    },
  },
];
