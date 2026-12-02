"use client";

import { useSyncExternalStore } from "react";

export type ThemeChoice = "system" | "light" | "dark";

const listeners = new Set<() => void>();
const media = () => window.matchMedia("(prefers-color-scheme: dark)");

function read(): ThemeChoice {
  const t = window.localStorage.getItem("theme");
  return t === "light" || t === "dark" ? t : "system";
}

function apply() {
  const choice = read();
  const dark = choice === "dark" || (choice === "system" && media().matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  listeners.forEach((l) => l());
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  const m = media();
  m.addEventListener("change", apply);
  return () => {
    listeners.delete(listener);
    m.removeEventListener("change", apply);
  };
}

export function setTheme(choice: ThemeChoice) {
  if (choice === "system") window.localStorage.removeItem("theme");
  else window.localStorage.setItem("theme", choice);
  apply();
}

/** The theme picked (system / light / dark) and the one showing now. */
export function useTheme() {
  const choice = useSyncExternalStore(subscribe, read, () => "system" as ThemeChoice);
  const resolved = useSyncExternalStore<"light" | "dark">(
    subscribe,
    () => (document.documentElement.dataset.theme === "dark" ? "dark" : "light"),
    () => "light" as const,
  );
  return { choice, resolved, setTheme };
}

/** Per host, so a firm's own domain and the shared platform host never paint each other's colour. */
const brandKey = () => `brand:${window.location.host}`;

/** Remember the firm's colour so the next visit paints it before sign-in data arrives. */
export function setBrand(hex: string) {
  document.documentElement.style.setProperty("--brand-base", hex);
  try {
    window.localStorage.setItem(brandKey(), hex);
  } catch {}
}

/** Forget the firm's colour on sign-out: back to the stylesheet's default. */
export function clearBrand() {
  document.documentElement.style.removeProperty("--brand-base");
  try {
    window.localStorage.removeItem(brandKey());
  } catch {}
}
