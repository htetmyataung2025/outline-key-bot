<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'
import {
  SpeedometerOutline, BarChartOutline, KeyOutline, SettingsOutline,
} from '@vicons/ionicons5'

// Bottom bar stays minimal: exactly 4 big tabs, Config always visible.
// Every other page (Slips, Sales, Redeem, Users) lives in the top
// hamburger menu in AppHeader — nothing is crammed down here.
const route = useRoute()
const router = useRouter()

const items = [
  { path: '/overview', label: 'Overview', icon: SpeedometerOutline },
  { path: '/insights', label: 'Insights', icon: BarChartOutline },
  { path: '/keys', label: 'Keys', icon: KeyOutline },
  { path: '/settings', label: 'Config', icon: SettingsOutline },
]

function navigate(path: string) {
  triggerHaptic('light')
  if (route.path !== path) router.push(path)
}
</script>

<template>
  <nav class="mobile-nav" aria-label="Main">
    <button
      v-for="item in items"
      :key="item.path"
      class="mobile-nav-item"
      :class="{ active: route.path.startsWith(item.path) }"
      :aria-current="route.path.startsWith(item.path) ? 'page' : undefined"
      @click="navigate(item.path)"
    >
      <component :is="item.icon" class="mobile-icon" />
      <span class="item-label">{{ item.label }}</span>
    </button>
  </nav>
</template>

<style scoped>
.mobile-nav {
  position: fixed;
  bottom: 0;
  left: 0;
  right: 0;
  height: calc(68px + env(safe-area-inset-bottom, 0px));
  padding: 0 12px env(safe-area-inset-bottom, 0px);
  background: rgba(10, 15, 28, 0.96);
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  display: flex;
  align-items: stretch;
  z-index: 1000;
}
.mobile-nav-item {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  background: transparent;
  border: none;
  color: var(--text-4);
  cursor: pointer;
  position: relative;
  -webkit-tap-highlight-color: transparent;
}
.mobile-nav-item.active {
  color: var(--accent);
}
.mobile-nav-item.active::before {
  content: '';
  position: absolute;
  top: 0;
  width: 32px;
  height: 3px;
  border-radius: 0 0 4px 4px;
  background: linear-gradient(90deg, #a78bfa, #10b981);
}
.mobile-icon {
  width: 25px;
  height: 25px;
}
.item-label {
  font-size: 12px;
  font-weight: 650;
  white-space: nowrap;
}
</style>
