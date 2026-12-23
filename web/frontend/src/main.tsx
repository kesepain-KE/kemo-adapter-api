import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './store/appearance'
import App from './App'
import './styles.css'
import './styles/polish.css'
import './styles/icon-motion.css'
import './styles/patterns.css'

const root = document.getElementById('root')
if (!root) throw new Error('root element not found')

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
