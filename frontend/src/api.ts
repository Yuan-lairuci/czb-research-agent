/**
 * 后端 API 客户端：统一 BASE、错误解析、PDF 原件获取。
 * 契约见 backend/app/api/{pdf_library,qa}.py。
 */
import type {
  AgentThought,
  AskRequest,
  AskResponse,
  BlockTranslation,
  ByPaperResponse,
  ChartResponse,
  ChartType,
  CitationGraph,
  DedupScanResponse,
  DiagramKind,
  DiagramResponse,
  FeedbackResponse,
  FetchJobOut,
  FetchResponse,
  FutureWorkResponse,
  GraphAnalyzeResponse,
  GraphBuildResponse,
  IndexResponse,
  OutlineResponse,
  PaperInfo,
  PaperListResponse,
  PaperTranslateResponse,
  ParsedContract,
  QaStatusResponse,
  ReferencesResponse,
  RefStyle,
  ReviewResponse,
  SearchResponse,
  TrackItem,
  TrackListResponse,
  TrackRunResponse,
  TranslateDirection,
  VersionDiffRequest,
  VersionDiffResponse,
  TranslateResponse,
  Zh2EnResponse,
} from './types'

// 后端地址：开发默认直连本地 8000；生产构建走同源 /api（nginx 反代）。均可用 VITE_API_BASE 覆盖
export const BASE = import.meta.env.VITE_API_BASE ?? (import.meta.env.DEV ? 'http://localhost:8000' : '')

/** 本会话内上传过的 PDF 原件（服务端暂无文件下载接口时供阅读器渲染）。 */
export const localPdfCache = new Map<string, File>()

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function parseError(res: Response): Promise<ApiError> {
  let detail = `HTTP ${res.status}`
  try {
    const body = await res.json()
    if (body && typeof body.detail === 'string') detail = body.detail
  } catch {
    /* 非 JSON 错误体，保留状态码信息 */
  }
  return new ApiError(res.status, detail)
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, init)
  if (!res.ok) throw await parseError(res)
  return (await res.json()) as T
}

export function uploadPaper(file: File): Promise<PaperInfo> {
  const form = new FormData()
  form.append('file', file)
  return request<PaperInfo>('/api/library/papers', { method: 'POST', body: form })
}

export function listPapers(): Promise<PaperListResponse> {
  return request<PaperListResponse>('/api/library/papers')
}

export function deletePaper(paperId: string): Promise<{ deleted: string }> {
  return request<{ deleted: string }>(`/api/library/papers/${paperId}`, { method: 'DELETE' })
}

export function getParsed(paperId: string): Promise<ParsedContract> {
  return request<ParsedContract>(`/api/library/papers/${paperId}/parsed`)
}

export function dedupScan(): Promise<DedupScanResponse> {
  return request<DedupScanResponse>('/api/library/dedup/scan', { method: 'POST' })
}

/** 同工作版本差异：章节级对比 + LLM 版本差异总结。 */
export function versionDiff(req: VersionDiffRequest): Promise<VersionDiffResponse> {
  return request<VersionDiffResponse>('/api/library/dedup/version-diff', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  })
}

export function indexPaper(paperId: string): Promise<IndexResponse> {
  return request<IndexResponse>('/api/qa/index', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paper_id: paperId }),
  })
}

export function qaStatus(): Promise<QaStatusResponse> {
  return request<QaStatusResponse>('/api/qa/status')
}

export function askQa(req: AskRequest): Promise<AskResponse> {
  return request<AskResponse>('/api/qa/ask', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(req),
  })
}

/**
 * SSE 流式问答：data: {"delta","done"[,"answer","sources","verified","error"]}。
 * 每帧回调 onDelta（增量正文），返回最终 AskResponse（含溯源）。
 */
export async function askQaStream(
  req: AskRequest,
  onDelta: (delta: string, full: string) => void,
  onThought?: (thought: AgentThought) => void,
): Promise<AskResponse> {
  const res = await fetch(`${BASE}/api/qa/ask/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify(req),
  })
  if (!res.ok) throw await parseError(res)
  const reader = res.body?.getReader()
  if (!reader) throw new ApiError(0, '流式响应不可用')
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let full = ''
  let final: AskResponse | null = null
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const frames = buffer.split('\n\n')
    buffer = frames.pop() ?? ''
    for (const frame of frames) {
      for (const line of frame.split('\n')) {
        if (!line.startsWith('data: ')) continue
        try {
          const obj = JSON.parse(line.slice(6).trim()) as {
            delta?: string
            done?: boolean
            answer?: string
            sources?: AskResponse['sources']
            verified?: boolean
            error?: string
            thought?: AgentThought
            thoughts?: AgentThought[]
          }
          if (typeof obj.error === 'string' && obj.error) throw new ApiError(502, obj.error)
          if (obj.thought && typeof obj.thought.tool === 'string') {
            // Agent 思考轨迹：任务规划与工具调用实时回调
            onThought?.(obj.thought)
          }
          if (typeof obj.delta === 'string' && obj.delta) {
            full += obj.delta
            onDelta(obj.delta, full)
          }
          if (obj.done && typeof obj.answer === 'string') {
            final = {
              answer: obj.answer,
              sources: obj.sources ?? [],
              verified: obj.verified ?? true,
              thoughts: obj.thoughts,
            }
          }
        } catch (e) {
          if (e instanceof ApiError) throw e
          /* 忽略无法解析的帧 */
        }
      }
    }
  }
  if (!final) throw new ApiError(502, '流式响应异常：未收到结束帧')
  return final
}

/**
 * 取 PDF 原件字节：
 * 1) 本会话上传缓存；2) GET /api/library/papers/{id}/file（后端若补文件接口即生效）；
 * 3) GET /api/library/papers/{id}（约定里它下载原件；若返回 JSON 则视为无原件）。
 * 都拿不到返回 null，阅读器降级为解析文本视图。
 */
/** PDF 原件直链（渐进式 Range 加载用）。 */
export function paperPdfUrl(paperId: string): string {
  return `${BASE}/api/library/papers/${paperId}/file`
}

export async function fetchPaperPdf(paperId: string): Promise<Uint8Array | null> {
  const cached = localPdfCache.get(paperId)
  if (cached) return new Uint8Array(await cached.arrayBuffer())

  const candidates = [`${BASE}/api/library/papers/${paperId}/file`, `${BASE}/api/library/papers/${paperId}`]
  for (const url of candidates) {
    try {
      const res = await fetch(url, { headers: { Accept: 'application/pdf' } })
      if (!res.ok) continue
      const type = res.headers.get('Content-Type') || ''
      if (!type.includes('pdf') && !type.includes('octet-stream')) continue
      return new Uint8Array(await res.arrayBuffer())
    } catch {
      /* 网络异常时继续尝试下一个来源 */
    }
  }
  return null
}

// ============ 通用错误辅助 ============

/** 生成服务未配置/不可用判定：UI 显示"模型服务未配置"占位。
 *  仅按后端 LLM 报错文案判定（"生成服务不可用"等）——不按状态码全捕获，
 *  避免检索/图谱等非 LLM 故障（503/502）被误报成"模型服务未配置"。 */
export function isModelUnavailable(e: unknown): boolean {
  if (e instanceof ApiError) {
    return /生成服务不可用|模型服务未配置|未配置大模型|LLM/i.test(e.message)
  }
  return false
}

/** 后端不可达（网络层失败）。 */
export function isBackendUnreachable(e: unknown): boolean {
  return !(e instanceof ApiError) && e instanceof Error && /fetch|network|Failed to fetch/i.test(e.message)
}

// ============ 模块三 翻译 ============

export function translateText(
  text: string,
  direction: TranslateDirection = 'en2zh',
): Promise<TranslateResponse> {
  return request<TranslateResponse>('/api/translate/text', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, direction, stream: false }),
  })
}

/**
 * SSE 流式翻译：data: {"delta","done"[,"translated","engine"]} … data: [DONE]。
 * 每帧回调 onDelta（增量文本），返回最终全文。
 */
export async function translateTextStream(
  text: string,
  direction: TranslateDirection,
  onDelta: (delta: string, full: string) => void,
  signal?: AbortSignal,
): Promise<TranslateResponse> {
  const res = await fetch(`${BASE}/api/translate/text`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    body: JSON.stringify({ text, direction, stream: true }),
    signal,
  })
  if (!res.ok) throw await parseError(res)
  const reader = res.body?.getReader()
  if (!reader) throw new ApiError(0, '流式响应不可用')
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let full = ''
  let engine = ''
  for (;;) {
    let chunk: ReadableStreamReadResult<Uint8Array>
    try {
      chunk = await reader.read()
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') throw e
      throw new ApiError(502, `流式翻译中断：${e instanceof Error ? e.message : String(e)}`)
    }
    const { done, value } = chunk
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const frames = buffer.split('\n\n')
    buffer = frames.pop() ?? ''
    for (const frame of frames) {
      for (const line of frame.split('\n')) {
        if (!line.startsWith('data: ')) continue
        const payload = line.slice(6).trim()
        if (payload === '[DONE]') continue
        try {
          const obj = JSON.parse(payload) as {
            delta?: string
            done?: boolean
            translated?: string
            engine?: string
            error?: string
          }
          if (typeof obj.error === 'string' && obj.error) {
            throw new ApiError(502, obj.error)
          }
          if (typeof obj.delta === 'string' && obj.delta) {
            full += obj.delta
            onDelta(obj.delta, full)
          }
          if (obj.done && typeof obj.translated === 'string') {
            full = obj.translated
            if (typeof obj.engine === 'string') engine = obj.engine
          }
        } catch (e) {
          if (e instanceof ApiError) throw e
          /* 忽略无法解析的帧 */
        }
      }
    }
  }
  return { translated: full, engine }
}

export function translatePage(
  paperId: string,
  pageNo: number,
  direction: TranslateDirection = 'en2zh',
): Promise<BlockTranslation[]> {
  return request<BlockTranslation[]>('/api/translate/page', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paper_id: paperId, page_no: pageNo, direction }),
  })
}

/** GET /api/translate/paper/{id}?direction=&fill= （fill=true 补译缺页） */
export function translatePaper(
  paperId: string,
  direction: TranslateDirection = 'en2zh',
  fill = false,
): Promise<PaperTranslateResponse> {
  return request<PaperTranslateResponse>(
    `/api/translate/paper/${paperId}?direction=${direction}&fill=${fill ? 'true' : 'false'}`,
  )
}

// ============ 模块四 检索推荐 ============

export function recommendSearch(query: string, limit = 10): Promise<SearchResponse> {
  return request<SearchResponse>('/api/recommend/search', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, limit }),
  })
}

export function recommendFetch(arxivId: string): Promise<FetchJobOut> {
  return request<FetchJobOut>('/api/recommend/fetch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ arxiv_id: arxivId }),
  })
}

export function recommendFetchJob(jobId: string): Promise<FetchJobOut> {
  return request<FetchJobOut>(`/api/recommend/fetch/job/${jobId}`)
}

export function recommendByPaper(paperId: string, topK = 10): Promise<ByPaperResponse> {
  return request<ByPaperResponse>('/api/recommend/by-paper', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paper_id: paperId, top_k: topK }),
  })
}

export function recommendFeedback(
  like: boolean,
  ids: { s2_id?: string; arxiv_id?: string },
): Promise<FeedbackResponse> {
  return request<FeedbackResponse>('/api/recommend/feedback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...ids, like }),
  })
}

// ============ arXiv 版本追踪 ============

export function trackAdd(arxivId: string): Promise<TrackItem> {
  return request<TrackItem>('/api/track/add', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ arxiv_id: arxivId }),
  })
}

export function trackList(): Promise<TrackListResponse> {
  return request<TrackListResponse>('/api/track/list')
}

export function trackRun(): Promise<TrackRunResponse> {
  return request<TrackRunResponse>('/api/track/run', { method: 'POST' })
}

// ============ 模块五 引用图谱 ============

export function graphBuild(paperIds?: string[]): Promise<GraphBuildResponse> {
  return request<GraphBuildResponse>('/api/graph/build', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(paperIds ? { paper_ids: paperIds } : {}),
  })
}

export function graphAnalyze(graphId: string): Promise<GraphAnalyzeResponse> {
  return request<GraphAnalyzeResponse>('/api/graph/analyze', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ graph_id: graphId }),
  })
}

export function graphGet(graphId: string): Promise<CitationGraph> {
  return request<CitationGraph>(`/api/graph/${graphId}`)
}

export function graphReview(graphId: string, topic?: string): Promise<ReviewResponse> {
  return request<ReviewResponse>('/api/graph/review', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(topic ? { graph_id: graphId, topic } : { graph_id: graphId }),
  })
}

export function graphFutureWork(graphId: string): Promise<FutureWorkResponse> {
  return request<FutureWorkResponse>('/api/graph/future-work', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ graph_id: graphId }),
  })
}

// ============ 模块六 写作 Copilot ============

export function writingOutline(idea: string, sections?: string[]): Promise<OutlineResponse> {
  return request<OutlineResponse>('/api/writing/outline', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(sections ? { idea, sections } : { idea }),
  })
}

export function writingReferences(params: {
  topic?: string
  paper_ids?: string[]
  style?: RefStyle
  limit?: number
}): Promise<ReferencesResponse> {
  return request<ReferencesResponse>('/api/writing/references', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params),
  })
}

export function writingDiagram(kind: DiagramKind, description: string): Promise<DiagramResponse> {
  return request<DiagramResponse>('/api/writing/diagram', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind, description }),
  })
}

export function writingChart(params: {
  rows?: Array<Record<string, unknown>>
  csv_text?: string
  chart_type: ChartType
  title?: string
}): Promise<ChartResponse> {
  return request<ChartResponse>('/api/writing/chart', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params),
  })
}

export function writingZh2En(text: string): Promise<Zh2EnResponse> {
  return request<Zh2EnResponse>('/api/writing/zh2en', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  })
}


/** 受限 Python 沙箱执行（/api/execute/run）。 */
export function executePython(code: string): Promise<import('./types').ExecResponse> {
  return request<import('./types').ExecResponse>('/api/execute/run', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code }),
  })
}
