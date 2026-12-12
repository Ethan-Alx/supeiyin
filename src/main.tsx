import React from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./styles.css";

if (import.meta.env.MODE === "demo" && !("__TAURI_INTERNALS__" in window)) {
  document.body.classList.add("demo-mode");
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
