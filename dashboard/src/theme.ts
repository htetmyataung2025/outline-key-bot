import type { GlobalThemeOverrides } from 'naive-ui'

// Naive UI overrides — mirrors the CSS tokens in src/styles/tokens.css.
// Keep these hex values in sync with the :root variables there.
// Light Lavender theme (owner-picked 2026-12-12, "Style 1").
export const themeOverrides: GlobalThemeOverrides = {
  common: {
    primaryColor: '#7c3aed',
    primaryColorHover: '#8b5cf6',
    primaryColorPressed: '#6d28d9',
    primaryColorSuppl: '#7c3aed',
    infoColor: '#0284c7',
    successColor: '#059669',
    warningColor: '#d97706',
    errorColor: '#dc2626',
    bodyColor: '#f4f2fb',
    cardColor: '#ffffff',
    modalColor: '#ffffff',
    popoverColor: '#ffffff',
    tableColor: '#ffffff',
    textColorBase: '#1e1b2e',
    textColor1: '#1e1b2e',
    textColor2: '#45405c',
    textColor3: '#7a7594',
    borderColor: 'rgba(76, 29, 149, 0.1)',
    dividerColor: 'rgba(76, 29, 149, 0.07)',
    borderRadius: '14px',
    fontFamily: "'Plus Jakarta Sans', 'Pyidaungsu', system-ui, -apple-system, sans-serif",
    fontFamilyMono: "'JetBrains Mono', monospace",
  },
  Card: {
    borderColor: 'rgba(76, 29, 149, 0.08)',
    color: '#ffffff',
    textColor: '#1e1b2e',
    titleTextColor: '#1e1b2e',
    borderRadius: '20px',
  },
  DataTable: {
    headerColor: '#f6f3fd',
    headerTextColor: '#7a7594',
    borderColor: 'rgba(76, 29, 149, 0.08)',
    thFontWeight: '600',
    tdColorHover: 'rgba(124, 58, 237, 0.04)',
  },
  Button: {
    borderRadiusMedium: '12px',
    fontWeight: '600',
  },
  Tabs: {
    tabTextColorActiveLine: '#7c3aed',
    tabTextColorHoverLine: '#8b5cf6',
    barColor: '#7c3aed',
  },
}
