import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './styles/prototype.css'
import './styles/widget-shell.css'
import App from './App'

const root = document.getElementById('root')
if (!root) throw new Error('#root 不存在')

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
