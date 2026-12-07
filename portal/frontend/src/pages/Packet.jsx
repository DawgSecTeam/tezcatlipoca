import { useEffect, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { api } from '../api'
import { Button, ErrorBanner, Spinner } from '../components/ui'
import { EmptyState } from '../components/kit'

export default function Packet({ hasPacket, onSessionExpired }) {
  const [markdown, setMarkdown] = useState(null)
  const [error, setError] = useState(null)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    if (!hasPacket) return
    let active = true
    api.packet().then(({ markdown }) => {
      if (active) setMarkdown(markdown)
    }).catch((err) => {
      if (!active) return
      if (err.status === 401) onSessionExpired()
      else setError(err)
    })
    return () => { active = false }
  }, [hasPacket, onSessionExpired, attempt])

  if (!hasPacket || error?.status === 404) {
    return <EmptyState icon="packet" title="Packet unavailable">The organizers haven't added a competitor packet for this run.</EmptyState>
  }

  if (error) {
    return (
      <div className="mx-auto max-w-3xl space-y-4">
        <ErrorBanner error={error} />
        <Button onClick={() => { setError(null); setAttempt(attempt + 1) }}>Try again</Button>
      </div>
    )
  }

  if (markdown === null) {
    return <div className="flex justify-center py-20" role="status"><Spinner /><span className="sr-only">Loading packet</span></div>
  }

  return (
    <main className="packet-content panel rise mx-auto max-w-4xl p-5 sm:p-10 lg:p-12">
      <Markdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        disallowedElements={['img']}
        components={{ table: ({ children }) => (
          <div className="overflow-x-auto"><table>{children}</table></div>
        ) }}
      >{markdown}</Markdown>
    </main>
  )
}
