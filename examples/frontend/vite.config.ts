import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  base: "/static/",
  server: { fs: { allow: [".", "../../public/vendor/notelligent-ui", "../../vendor/notelligent-ui"] } },
  build: { target: "es2022", manifest: true, sourcemap: false },
});
