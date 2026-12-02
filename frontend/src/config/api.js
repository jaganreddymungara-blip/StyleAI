const configuredApiUrl =
  import.meta.env.VITE_API_URL?.trim() || "http://127.0.0.1:8000";

export const API_ROOT_URL = configuredApiUrl
  .replace(/\/+$/, "")
  .replace(/\/api$/i, "");

export const API_BASE_URL = `${API_ROOT_URL}/api`;
