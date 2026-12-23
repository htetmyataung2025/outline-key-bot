import { createApp } from 'vue'
import { createPinia } from 'pinia'
import router from './router'
import App from './App.vue'
import './styles/tokens.css'
import './styles/he-theme.css'
import './styles/animations.css'
import { countUp } from './directives/countUp'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.directive('countup', countUp)
app.mount('#app')
