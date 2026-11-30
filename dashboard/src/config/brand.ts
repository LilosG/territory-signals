/** Per-client brand values. Controlled at build time via PUBLIC_BRAND (defaults to 'kaiser'). */
export interface Brand {
  key: string;
  name: string;
  shortName: string;
  initials: string;
  tagline: string;
  workerName: string;
  /** CSS custom property values injected on :root; tokens.css consumes them. */
  colors: {
    accent: string;      // deep navy
    accentStrong: string;
    accentSoft: string;  // tinted surface
    accentFg: string;    // text on accent
  };
  fontFamily: string;
}

export const BRANDS: Record<string, Brand> = {
  kaiser: {
    key: 'kaiser',
    name: 'The Kaiser Team',
    shortName: 'Kaiser Team',
    initials: 'KT',
    tagline: 'Territory intelligence',
    workerName: 'kaiser-team-signals',
    colors: {
      accent: '#0F172A',
      accentStrong: '#020617',
      accentSoft: '#F1F5F9',
      accentFg: '#FFFFFF',
    },
    fontFamily: "'Inter Variable', Inter, ui-sans-serif, system-ui, sans-serif",
  },
  lilos: {
    key: 'lilos',
    name: 'The Lilos Growth Team',
    shortName: 'Lilos Growth',
    initials: 'LG',
    tagline: 'Territory intelligence',
    workerName: 'lilos-growth-signals',
    colors: {
      accent: '#0F172A',
      accentStrong: '#020617',
      accentSoft: '#F1F5F9',
      accentFg: '#FFFFFF',
    },
    fontFamily: "'Inter Variable', Inter, ui-sans-serif, system-ui, sans-serif",
  },
};

const activeKey = (import.meta.env?.PUBLIC_BRAND || 'kaiser').toLowerCase();
export const brand: Brand = BRANDS[activeKey] ?? BRANDS.kaiser!;

/** On non-Kaiser demo deployments, swap client names in stored outreach drafts on the fly without touching the DB. */
export function rebrandText(text: string | null | undefined): string | null {
  if (text == null) return null;
  if (brand.key === 'kaiser') return text;
  return text
    .replace(/\bThe Kaiser Team\b/gi, brand.name)
    .replace(/\bKaiser Team\b/gi, brand.shortName)
    .replace(/\bKaiser\b/gi, brand.shortName);
}

export const brandCssVars = (b: Brand = brand) =>
  `:root{--brand-accent:${b.colors.accent};--brand-accent-strong:${b.colors.accentStrong};--brand-accent-soft:${b.colors.accentSoft};--brand-accent-fg:${b.colors.accentFg};--brand-font:${b.fontFamily};}`;
