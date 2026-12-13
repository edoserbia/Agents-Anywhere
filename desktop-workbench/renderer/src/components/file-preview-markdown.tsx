"use client"

import Markdown, { type Components } from "react-markdown"
import remarkGfm from "remark-gfm"
import remarkMath from "remark-math"
import rehypeKatex from "rehype-katex"
import { remarkStandaloneDisplayMath } from "@/lib/markdown-math"

import { cn } from "@/lib/utils"

const remarkPlugins = [remarkGfm, remarkMath, remarkStandaloneDisplayMath]
const rehypePlugins = [rehypeKatex]
const components: Components = {
  a: ({ href, children }) => href
    ? <a className="text-primary underline underline-offset-2" href={href} target="_blank" rel="noopener noreferrer">{children}</a>
    : <span>{children}</span>,
  img: ({ alt }) => <span className="italic text-muted-foreground">{alt}</span>,
  table: ({ children }) => (
    <div className="overflow-x-auto rounded-md border">
      <table className="w-full min-w-max border-collapse text-sm">{children}</table>
    </div>
  ),
  pre: ({ children }) => (
    <pre className="overflow-x-auto rounded-md border bg-muted/50 p-3 text-sm whitespace-pre">{children}</pre>
  ),
}

// File previews are untrusted documents. Only explicit web links can leave the reader.
function fileMarkdownUrl(url: string, attribute: string) {
  return attribute === "href" && /^https?:\/\//i.test(url) ? url : undefined
}

export function isMarkdownFile(name: string) {
  return /\.(md|markdown)$/i.test(name)
}

export function FilePreviewMarkdown({ content }: { content: string }) {
  return (
    <div className="h-full overflow-auto overscroll-contain">
      <article className={cn(
        "mx-auto max-w-4xl px-4 py-5 text-sm leading-relaxed wrap-anywhere sm:px-6 [&>*+*]:mt-4",
        "[&_h1]:text-2xl [&_h2]:text-xl [&_h3]:text-lg [&_h4]:text-base [&_:is(h1,h2,h3,h4,h5,h6)]:font-semibold",
        "[&_blockquote]:border-l-2 [&_blockquote]:pl-3 [&_blockquote]:text-muted-foreground",
        "[&_strong]:font-semibold [&_em]:italic [&_del]:line-through",
        "[&_ul]:list-disc [&_ol]:list-decimal [&_:is(ul,ol)]:pl-6 [&_.task-list-item]:list-none",
        "[&_thead]:bg-muted/50 [&_tr+tr]:border-t [&_td]:border-t [&_:is(th,td)]:px-3 [&_:is(th,td)]:py-2",
        "[&_:not(pre)>code]:rounded [&_:not(pre)>code]:bg-muted [&_:not(pre)>code]:px-1",
        "[&_.katex-display]:max-w-full [&_.katex-display]:overflow-x-auto [&_.katex-display]:overflow-y-hidden",
      )}>
        <Markdown remarkPlugins={remarkPlugins} rehypePlugins={rehypePlugins} components={components} skipHtml urlTransform={fileMarkdownUrl}>
          {content}
        </Markdown>
      </article>
    </div>
  )
}
