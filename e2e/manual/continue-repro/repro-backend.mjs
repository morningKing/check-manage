/**
 * 复现脚本（后端级）：批子会话首跑到终态 → continue 追加一轮 → 观察消息落库。
 * 用法: node repro-backend.mjs [--keep]
 * 不加 --keep 时终态后删除批任务清理现场。
 */
const API = 'http://127.0.0.1:3002'
const MODEL = 'opencode-go/deepseek-v4.1-flash'
const KEEP = process.argv.includes('--keep')

const sleep = (ms) => new Promise(r => setTimeout(r, ms))

async function login() {
  const r = await fetch(`${API}/auth/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: 'admin', password: 'admin123' }),
  })
  if (!r.ok) throw new Error(`login ${r.status}`)
  return (await r.json()).token
}
const H = (t) => ({ Authorization: `Bearer ${t}`, 'Content-Type': 'application/json' })

async function getMessages(token, sid) {
  const r = await fetch(`${API}/ai/chat/sessions/${sid}/messages`, { headers: H(token) })
  return r.json()
}

function brief(msgs) {
  return (msgs || []).map(m => ({
    role: m.role,
    text: (Array.isArray(m.content) ? m.content : [])
      .filter(p => p.type === 'text').map(p => (p.text || '').slice(0, 40)).join(' | '),
    seq: m.seq,
  }))
}

async function main() {
  const token = await login()
  console.log('[1] login ok')

  // 上传暂存文件
  const form = new FormData()
  form.append('file', new Blob([Buffer.from('复现：批子会话 continue 后前端会话记录缺失')], { type: 'text/plain' }), 'repro-input.txt')
  form.append('upload_session_id', `repro-${Date.now()}`)
  const up = await fetch(`${API}/ai/chat/batches/staging/upload`, {
    method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
  })
  if (up.status !== 201) throw new Error(`staging upload ${up.status}: ${await up.text()}`)
  const staged = await up.json()
  console.log('[2] staged:', staged.name, staged.path)

  // 创建批任务（单文件单子任务，提示词不用工具，快速终态）
  const cr = await fetch(`${API}/ai/chat/batches`, {
    method: 'POST', headers: H(token),
    body: JSON.stringify({
      name: `continue-repro-${Date.now()}`,
      prompt: '请直接回复一句话：第一轮完成。不要使用任何工具，不要读写文件。',
      model: MODEL,
      files: [staged],
    }),
  })
  if (cr.status !== 201) throw new Error(`create ${cr.status}: ${await cr.text()}`)
  const detail = await cr.json()
  const bid = detail.batch.id
  const sid = detail.sessions[0].id
  console.log('[3] batch', bid, 'child', sid, 'status', detail.batch.status)

  // 等终态
  const deadline = Date.now() + 300_000
  let st = ''
  while (Date.now() < deadline) {
    const d = await (await fetch(`${API}/ai/chat/batches/${bid}`, { headers: H(token) })).json()
    st = d.sessions[0].status
    if (['completed', 'failed', 'cancelled'].includes(st)) { console.log('[4] child terminal:', st); break }
    await sleep(3000)
  }
  if (!['completed', 'failed'].includes(st)) throw new Error('child not terminal: ' + st)

  const m1 = await getMessages(token, sid)
  console.log('[5] 首轮消息数:', (m1.messages || []).length)
  for (const b of brief(m1.messages)) console.log('   ', JSON.stringify(b))

  // continue 追加一轮
  const ct = await fetch(`${API}/ai/chat/batches/${bid}/sessions/${sid}/continue`, {
    method: 'POST', headers: H(token),
    body: JSON.stringify({ prompt: '请直接回复一句话：第二轮完成。仍然不要使用任何工具。' }),
  })
  console.log('[6] continue ->', ct.status, await ct.text())

  // 观察 continue 轮状态与消息增长
  const deadline2 = Date.now() + 300_000
  let lastCount = (m1.messages || []).length
  while (Date.now() < deadline2) {
    await sleep(5000)
    const d = await (await fetch(`${API}/ai/chat/batches/${bid}`, { headers: H(token) })).json()
    const cur = d.sessions[0].status
    const m = await getMessages(token, sid)
    const cnt = (m.messages || []).length
    if (cnt !== lastCount || cur !== 'running') {
      console.log(`[poll] status=${cur} messages=${cnt}`)
      lastCount = cnt
    }
    if (['completed', 'failed', 'cancelled'].includes(cur)) {
      console.log('[7] continue 轮终态:', cur, '消息总数:', cnt)
      for (const b of brief(m.messages)) console.log('   ', JSON.stringify(b))
      break
    }
  }

  if (!KEEP) {
    await fetch(`${API}/ai/chat/batches/${bid}?stop=1`, { method: 'DELETE', headers: { Authorization: `Bearer ${token}` } })
    console.log('[8] cleaned up', bid)
  } else {
    console.log('[8] kept batch', bid, 'child', sid)
  }
}

main().catch(e => { console.error('REPRO FAIL:', e.message); process.exit(1) })
