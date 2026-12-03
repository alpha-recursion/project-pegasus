import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/ui.css";
import "./styles/data.css";
import "./styles/shell.css";
import "./styles/screens.css";
import "./styles/screens-core.css";
import "./styles/chat.css";
import "./styles/screens-more.css";
import "./styles/screens-admin.css";
import { App } from "./App";
import { markDesktop, syncTitleBar } from "./lib/desktop";

markDesktop();
syncTitleBar();

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
