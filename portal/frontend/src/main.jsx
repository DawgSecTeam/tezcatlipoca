import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import './index.css'
import { initTheme } from './components/ui'
import { ConfirmProvider, ToastProvider } from './components/kit'
import { portalPath } from './api'
import Home from './pages/Home'
import Console from './pages/Console'

initTheme()

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <BrowserRouter basename={portalPath('/').replace(/\/$/, '') || '/'}>
      <ToastProvider>
      <ConfirmProvider>
      <Routes>
        <Route path="/" element={<Home />} />
        <Route path="/packet" element={<Home />} />
        <Route path="/console/:team/:box" element={<Console />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      </ConfirmProvider>
      </ToastProvider>
    </BrowserRouter>
  </StrictMode>,
)
