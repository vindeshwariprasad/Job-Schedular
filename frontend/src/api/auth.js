import axios from "axios";

// Same-origin by default: the browser calls /api/v1 on whatever host served
// the page. In Docker, nginx proxies /api/ to the API container; in
// development, the Vite dev server proxies it (see vite.config.js). A
// hard-coded http://localhost:8000 only worked when the API happened to be
// published on the user's own machine, so the production stack (API not
// published) could not reach it. Set VITE_API_URL at build time only when
// the API lives on a different origin.
export const API_BASE_URL = import.meta.env.VITE_API_URL || "/api/v1";

// Shared axios instance that attaches the JWT token to every request
export const api = axios.create({
  baseURL: API_BASE_URL,
});

api.interceptors.request.use((config) => {
  const token = localStorage.getItem("token");
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// 401 interceptor: clear auth state on expired/invalid tokens
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem("token");
      localStorage.removeItem("user");
      // Redirect to login if not already there
      if (window.location.pathname !== "/login" && window.location.pathname !== "/register") {
        window.location.href = "/login";
      }
    }
    return Promise.reject(error);
  }
);

export const register = (username, email, password) =>
  api.post("/auth/register", { username, email, password }).then((res) => res.data);

export const login = (username, password) =>
  api.post("/auth/login", { username, password }).then((res) => res.data);

export const getMe = () => api.get("/auth/me").then((res) => res.data);

// Revokes every token of the current user on the server (all devices), so a
// copied/stolen token stops working too - not just this browser's copy.
export const logoutEverywhere = () => api.post("/auth/logout");
