/**
 * Design tokens: the single source for colour, shape and motion.
 *
 * The web app mirrors these as CSS variables in app/globals.css. They are plain
 * values with no web imports, so the coming mobile app (React Native) can import
 * this file as it is and look the same.
 */

export const colors = {
  light: {
    canvas: "#f4f5f8",
    surface: "#ffffff",
    surface2: "#f8f9fb",
    line: "#e6e8ee",
    ink: "#0b1220",
    muted: "#667085",
    gain: "#15803d",
    loss: "#dc2626",
  },
  dark: {
    canvas: "#090d15",
    surface: "#111725",
    surface2: "#161e2f",
    line: "#222b3d",
    ink: "#e8ebf1",
    muted: "#8d97a9",
    gain: "#34d399",
    loss: "#f87171",
  },
} as const;

/** Default brand colour; each firm sets its own (Settings → Branding). */
export const defaultBrand = "#0f766e";

/** Series colours for charts, chosen to stay apart from each other in both themes. */
export const chartPalette = ["#0d9488", "#6366f1", "#f59e0b", "#ec4899", "#0ea5e9", "#84cc16", "#a855f7", "#f97316", "#64748b", "#14b8a6"];

export const radius = { sm: 8, md: 12, lg: 16, xl: 20, pill: 999 } as const;

/** Durations in milliseconds. Short on purpose: motion should never make anyone wait. */
export const motion = {
  fast: 140,
  base: 220,
  slow: 420,
  /** cubic-bezier for things entering the screen */
  easeOut: [0.22, 1, 0.36, 1] as const,
  spring: { type: "spring", stiffness: 520, damping: 38, mass: 0.8 } as const,
} as const;

/** Breakpoints in px, matching Tailwind's sm / md / lg. Below `lg` the app shows the phone layout. */
export const breakpoints = { sm: 640, md: 768, lg: 1024 } as const;
