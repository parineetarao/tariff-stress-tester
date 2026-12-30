import axios from 'axios'

const BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000'

const REQUEST_TIMEOUT_MS = 90_000
const WAKE_TIMEOUT_MS = 100_000
const WAKE_RETRY_MS = 5_000

let waking = null

// The free-tier backend sleeps when idle. While it starts, requests fail (often
// without CORS headers), so wait for /health before sending real work.
export function wakeBackend() {
  if (!waking) {
    waking = (async () => {
      const deadline = Date.now() + WAKE_TIMEOUT_MS
      for (;;) {
        try {
          await axios.get(`${BASE}/health`, { timeout: 30_000 })
          return
        } catch (err) {
          if (Date.now() > deadline) throw err
          await new Promise((resolve) => setTimeout(resolve, WAKE_RETRY_MS))
        }
      }
    })().finally(() => {
      waking = null
    })
  }
  return waking
}

// Turn any API failure into a readable string (422 details are arrays).
export function errorMessage(err) {
  const detail = err.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    return detail.map((d) => d.msg.replace(/^Value error, /, '')).join('; ')
  }
  if (!err.response) {
    return 'Could not reach the analysis server. It may still be starting up — please try again in a minute.'
  }
  return `The server returned an error (${err.response.status}). Please try again.`
}

async function post(path, body) {
  await wakeBackend()
  const { data } = await axios.post(`${BASE}${path}`, body, {
    timeout: REQUEST_TIMEOUT_MS,
  })
  return data
}

export function analyzePortfolio(holdings, initialValue) {
  return post('/portfolio/analyze', { holdings, initial_value: initialValue })
}

export function comparePortfolios(portfolioA, portfolioB) {
  return post('/portfolio/compare', {
    portfolio_a: portfolioA,
    portfolio_b: portfolioB,
  })
}
