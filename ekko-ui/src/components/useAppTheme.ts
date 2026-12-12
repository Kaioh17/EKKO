import { useEffect } from "react";

/** For the overlay windows: follow the main window's light/dark toggle. Same origin, so it arrives as a storage event. */
export function useAppTheme() {
  useEffect(() => {
    const apply = () => { document.documentElement.dataset.theme = localStorage.getItem("theme") === "dark" ? "dark" : "light"; };
    apply();
    window.addEventListener("storage", apply);
    return () => window.removeEventListener("storage", apply);
  }, []);
}
