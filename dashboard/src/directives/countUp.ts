import type { Directive } from 'vue'

// 3) Number count-up: v-countup="1234" rolls 0 -> value on mount and
// animates between values when the real backend number changes.
type CountEl = HTMLElement & { __countRaf?: number; __countVal?: number }

function animate(el: CountEl, to: number) {
  const from = el.__countVal ?? 0
  el.__countVal = to
  if (el.__countRaf) cancelAnimationFrame(el.__countRaf)
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  if (reduced || from === to) {
    el.textContent = Math.round(to).toLocaleString()
    return
  }
  const start = performance.now()
  const duration = 1600
  const tick = (now: number) => {
    const t = Math.min(1, (now - start) / duration)
    if (t >= 1) {
      // easeOutExpo never reaches 1 (at t=1 it is 1-2^-10=0.999...),
      // which left e.g. 2000 displayed as 1998. Snap to exact target.
      el.textContent = Math.round(to).toLocaleString()
      return
    }
    const eased = 1 - Math.pow(2, -10 * t) // easeOutExpo, longer roll
    el.textContent = Math.round(from + (to - from) * eased).toLocaleString()
    el.__countRaf = requestAnimationFrame(tick)
  }
  el.__countRaf = requestAnimationFrame(tick)
}

export const countUp: Directive<CountEl, number> = {
  mounted(el, binding) {
    animate(el, Number(binding.value) || 0)
  },
  updated(el, binding) {
    const to = Number(binding.value) || 0
    if (to !== el.__countVal) animate(el, to)
  },
  unmounted(el) {
    if (el.__countRaf) cancelAnimationFrame(el.__countRaf)
  },
}
