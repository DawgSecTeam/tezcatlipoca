import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

export default function MarkdownView({ children, className = '', disallowedElements }) {
  return (
    <div className={`prose-tez ${className}`}>
      <Markdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        disallowedElements={disallowedElements}
        components={{
          table: ({ children: rows }) => (
            <div className="table-scroll"><table>{rows}</table></div>
          ),
        }}
      >
        {children || ''}
      </Markdown>
    </div>
  )
}
