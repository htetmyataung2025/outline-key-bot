import type { GlobalThemeOverrides } from 'naive-ui'

// Naive UI overrides — mirrors the CSS tokens in src/styles/tokens.css.
// Keep these hex values in sync with the :root variables there.
export const themeOverrides: GlobalThemeOverrides = {
  common: {
    primaryColor: '#34d399',
    primaryColorHover: '#34d399',
    primaryColorPressed: '#059669',
    primaryColorSuppl: '#34d399',
    infoColor: '#0ea5e9',
    successColor: '#34d399',
    warningColor: '#f59e0b',
    errorColor: '#ef4444',
    bodyColor: '#070814',
    cardColor: '#12102a',
    modalColor: '#12102a',
    popoverColor: '#12102a',
    tableColor: '#12102a',
    textColorBase: '#eef0ff',
    textColor1: '#eef0ff',
    textColor2: '#dbe2ff',
    textColor3: '#c4b5fd',
    borderColor: 'rgba(255, 255, 255, 0.08)',
    dividerColor: 'rgba(255, 255, 255, 0.06)',
    borderRadius: '18px',
    fontFamily: "system-ui, -apple-system, sans-serif",
    fontFamilyMono: "'JetBrains Mono', monospace",
  },
  Card: {
    borderColor: 'rgba(255, 255, 255, 0.08)',
    color: '#12102a',
    textColor: '#eef0ff',
    titleTextColor: '#eef0ff',
    borderRadius: '18px',
  },
  DataTable: {
    headerColor: '#0d0b22',
    headerTextColor: '#c4b5fd',
    borderColor: 'rgba(255, 255, 255, 0.07)',
    thFontWeight: '600',
    tdColorHover: 'rgba(255, 255, 255, 0.03)',
  },
  Button: {
    borderRadiusMedium: '10px',
    fontWeight: '600',
  },
  Tabs: {
    tabTextColorActiveLine: '#34d399',
    tabTextColorHoverLine: '#34d399',
    barColor: '#34d399',
  },
}
