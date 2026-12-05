import React from "react";
import { createRoot } from "react-dom/client";
import "./styles.css";
import { Dashboard } from "./pages/Dashboard";
import { ScreenPage } from "./pages/ScreenPage";

// Routes:  /  or /dashboard   → supervisor dashboard
//          /screen/<name>      → kiosk screen; shows the robot assigned to <name> on the dashboard
//                                (R1 … R5 show that robot until reassigned)
const path = location.pathname.replace(/\/+$/, "");
const screenMatch = path.match(/^\/screen\/([A-Za-z0-9][A-Za-z0-9_.-]{0,31})$/);

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {screenMatch ? <ScreenPage name={/^r[1-9]$/i.test(screenMatch[1]) ? screenMatch[1].toUpperCase() : screenMatch[1]} /> : <Dashboard />}
  </React.StrictMode>,
);
