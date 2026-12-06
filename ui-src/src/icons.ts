export const ICONS = {
  antigravity: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" aria-hidden="true">
    <path d="M12 2.5C12.8 7.6 16.4 11.2 21.5 12C16.4 12.8 12.8 16.4 12 21.5C11.2 16.4 7.6 12.8 2.5 12C7.6 11.2 11.2 7.6 12 2.5Z" fill="url(#ag-grad)"/>
    <defs>
      <linearGradient id="ag-grad" x1="3" y1="3" x2="21" y2="21" gradientUnits="userSpaceOnUse">
        <stop stop-color="#3B82F6"/>
        <stop offset="0.55" stop-color="#6366F1"/>
        <stop offset="1" stop-color="#14B8A6"/>
      </linearGradient>
    </defs>
  </svg>`,

  antigravityMini: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true">
    <path d="M8 1.5C8.55 5.1 10.9 7.45 14.5 8C10.9 8.55 8.55 10.9 8 14.5C7.45 10.9 5.1 8.55 1.5 8C5.1 7.45 7.45 5.1 8 1.5Z" fill="currentColor"/>
  </svg>`,

  codex: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M12 3.2L19.4 7.5V16.5L12 20.8L4.6 16.5V7.5L12 3.2Z"/>
    <path d="M12 7.5L16 9.8V14.2L12 16.5L8 14.2V9.8L12 7.5Z" opacity="0.65"/>
    <circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/>
  </svg>`,

  codexMini: `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">
    <polygon points="8,1.8 13.4,4.9 13.4,11.1 8,14.2 2.6,11.1 2.6,4.9"/>
    <circle cx="8" cy="8" r="1.5" fill="currentColor" stroke="none"/>
  </svg>`,

  claude: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
    <path d="M12 3.2v17.6M3.2 12h17.6M5.8 5.8l12.4 12.4M18.2 5.8L5.8 18.2"/>
    <circle cx="12" cy="12" r="2.2" fill="currentColor" stroke="none"/>
  </svg>`,

  claudeMini: `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
    <path d="M8 2.2v11.6M2.2 8h11.6M3.9 3.9l8.2 8.2M12.1 3.9L3.9 12.1"/>
  </svg>`,

  arrowRight: `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M3 8h10M9.5 4.5L13 8l-3.5 3.5"/>
  </svg>`,

  search: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="7" cy="7" r="4.8"/>
    <path d="M10.8 10.8L14 14"/>
  </svg>`,

  folder: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M2 4.3A1.3 1.3 0 013.3 3h2.8l1.3 1.5h5.3A1.3 1.3 0 0114 5.8v5.9A1.3 1.3 0 0112.7 13H3.3A1.3 1.3 0 012 11.7V4.3z"/>
  </svg>`,

  chevronDown: `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M4 6l4 4 4-4"/>
  </svg>`,

  chevronRight: `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M6 4l4 4-4 4"/>
  </svg>`,

  refresh: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M13.5 8a5.5 5.5 0 11-1.35-3.6M13.5 3.2v2.9h-2.9"/>
  </svg>`,

  moon: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M13.2 9.7A5.5 5.5 0 016.3 2.8a5.5 5.5 0 106.9 6.9z"/>
  </svg>`,

  sun: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="8" cy="8" r="3"/>
    <path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/>
  </svg>`,

  sidebar: `<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <rect x="1.8" y="2.5" width="12.4" height="11" rx="2"/>
    <path d="M5.8 2.5v11"/>
  </svg>`,

  shieldLock: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M8 1.8L13 3.8v3.9c0 3.1-2.1 5.6-5 6.5-2.9-.9-5-3.4-5-6.5V3.8L8 1.8z"/>
    <path d="M6 8l1.4 1.4L10.3 6.5"/>
  </svg>`,

  shieldWarn: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M8 1.8L13 3.8v3.9c0 3.1-2.1 5.6-5 6.5-2.9-.9-5-3.4-5-6.5V3.8L8 1.8z"/>
    <path d="M8 5.4v3.1M8 10.9h.01"/>
  </svg>`,

  check: `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M3.2 8.4l3.1 3.1 6.5-6.8"/>
  </svg>`,

  x: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M4 4l8 8M12 4l-8 8"/>
  </svg>`,

  stop: `<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" aria-hidden="true">
    <rect x="3.5" y="3.5" width="9" height="9" rx="1.6"/>
  </svg>`,

  terminal: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M3.2 4.5L6.8 8l-3.6 3.5M8.2 11.5h4.6"/>
  </svg>`,

  globe: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="8" cy="8" r="5.8"/>
    <path d="M2.4 8h11.2M8 2.2c1.6 1.6 2.3 3.6 2.3 5.8s-.7 4.2-2.3 5.8M8 2.2C6.4 3.8 5.7 5.8 5.7 8s.7 4.2 2.3 5.8"/>
  </svg>`,

  file: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M4 2.2h5.2L12.5 5.5v8.3H4V2.2z"/>
    <path d="M9.2 2.2v3.3h3.3"/>
  </svg>`,

  copy: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <rect x="5.4" y="5.4" width="8.2" height="8.2" rx="1.6"/>
    <path d="M3.4 10.6H3a1.4 1.4 0 01-1.4-1.4V3A1.4 1.4 0 013 1.6h6.2A1.4 1.4 0 0110.6 3v.4"/>
  </svg>`,

  sparkle: `<svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true">
    <path d="M8 1.4c.4 3.2 2.4 5.2 5.6 5.6-3.2.4-5.2 2.4-5.6 5.6-.4-3.2-2.4-5.2-5.6-5.6 3.2-.4 5.2-2.4 5.6-5.6z"/>
  </svg>`,

  bell: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M4.5 6.8a3.5 3.5 0 017 0c0 2.7 1.1 3.8 1.6 4.4H2.9c.5-.6 1.6-1.7 1.6-4.4z"/>
    <path d="M6.6 13.1a1.5 1.5 0 002.8 0"/>
  </svg>`,

  grid: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">
    <rect x="2" y="2" width="5" height="5" rx="1.2"/>
    <rect x="9" y="2" width="5" height="5" rx="1.2"/>
    <rect x="2" y="9" width="5" height="5" rx="1.2"/>
    <rect x="9" y="9" width="5" height="5" rx="1.2"/>
  </svg>`,

  list: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
    <path d="M2.5 4h11M2.5 8h11M2.5 12h7.5"/>
  </svg>`,

  gauge: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M2.6 11.4a5.8 5.8 0 1110.8 0"/>
    <path d="M8 9.2l2.6-2.8"/>
    <circle cx="8" cy="9.6" r="1.1" fill="currentColor" stroke="none"/>
  </svg>`,

  chat: `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M3 3.2h10a1.2 1.2 0 011.2 1.2v6a1.2 1.2 0 01-1.2 1.2H6.4L3.2 13.8v-2.2H3a1.2 1.2 0 01-1.2-1.2v-6A1.2 1.2 0 013 3.2z"/>
  </svg>`,

  back: `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M10.5 3.5L6 8l4.5 4.5"/>
  </svg>`,

  bolt: `<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" aria-hidden="true">
    <path d="M9.2 1.6L3.6 8.8h3.8l-.6 5.6 5.6-7.2H8.6l.6-5.6z"/>
  </svg>`,
} as const;
