<template>
  <!-- pointer-events:none：粒子层绝不拦截点击；透明度走画布 style（整层平滑） -->
  <canvas v-if="season !== 'off'" ref="canvasEl" class="season-effects"
          :style="{ opacity }" aria-hidden="true" />
</template>

<script setup lang="ts">
/**
 * 四季彩蛋粒子层（canvas 2D，requestAnimationFrame）。
 *
 * 季节 → 粒子类型：春=花雨（花朵/花瓣）、夏=绿叶雨、秋=枫叶雨、冬=雪花。
 * color 非空时整层按该色渲染（覆盖季节默认配色）；透明度由外层 style 控制。
 * 性能：粒子数固定在几十的量级、rAF 在页面隐藏时由浏览器自动暂停；
 * devicePixelRatio 适配高分屏，resize 自适应。
 */
import { onMounted, onUnmounted, ref, watch } from 'vue'
import type { SeasonKind } from '@/composables/useSeasonEasterEgg'

const props = defineProps<{
  season: SeasonKind
  /** 自定义颜色（空串 = 季节默认配色） */
  color: string
  /** 整层透明度 0.1-1 */
  opacity: number
  /** 粒子密度倍率（0.2-3，1=季节基准数量） */
  density: number
}>()

type ParticleKind = 'flower' | 'petal' | 'leaf' | 'maple' | 'snow'

interface SeasonTheme {
  kinds: ParticleKind[]
  colors: string[]
  count: number
  speed: [number, number]
  size: [number, number]
  sway: [number, number]
}

const SEASON_THEMES: Record<Exclude<SeasonKind, 'off'>, SeasonTheme> = {
  spring: { kinds: ['flower', 'petal'], colors: ['#f9a8d4', '#fda4af', '#fbcfe8', '#fde68a'],
            count: 46, speed: [0.6, 1.6], size: [6, 14], sway: [20, 55] },
  summer: { kinds: ['leaf'], colors: ['#4ade80', '#22c55e', '#86efac', '#16a34a'],
            count: 46, speed: [0.7, 1.8], size: [7, 15], sway: [25, 60] },
  autumn: { kinds: ['maple'], colors: ['#e0662c', '#d35400', '#f39c12', '#c0392b'],
            count: 50, speed: [0.7, 1.9], size: [9, 18], sway: [25, 65] },
  winter: { kinds: ['snow'], colors: ['#ffffff', '#e0f2fe', '#f1f5f9'],
            count: 70, speed: [0.4, 1.1], size: [2, 8], sway: [12, 35] },
}

interface Particle {
  x0: number          // 基准横坐标（左右摆动叠加在其上）
  y: number
  size: number
  speed: number
  swayAmp: number
  swayFreq: number
  phase: number
  rot: number
  rotSpeed: number
  colorIdx: number
  kind: ParticleKind
}

const canvasEl = ref<HTMLCanvasElement | null>(null)

/** 枫叶归一化轮廓（x 右 y 下，尖端在 (0,-1)）：五裂锯齿多边形，绘制时按 size 缩放 */
const MAPLE_POINTS: Array<[number, number]> = [
  [0, -1], [0.10, -0.68], [0.30, -0.72], [0.24, -0.46], [0.50, -0.44],
  [0.38, -0.22], [0.62, -0.12], [0.30, -0.10], [0.34, 0.18], [0.12, 0.12],
  [0.10, 0.42], [0, 0.30],
  [-0.10, 0.42], [-0.12, 0.12], [-0.34, 0.18], [-0.30, -0.10], [-0.62, -0.12],
  [-0.38, -0.22], [-0.50, -0.44], [-0.24, -0.46], [-0.30, -0.72], [-0.10, -0.68],
]
let ctx: CanvasRenderingContext2D | null = null
let rafId: number | null = null
let particles: Particle[] = []
let lastTs = 0

function rand(min: number, max: number): number {
  return min + Math.random() * (max - min)
}

function spawn(theme: SeasonTheme, w: number, fromTop: boolean): Particle {
  return {
    x0: rand(0, w),
    y: fromTop ? rand(-40, -10) : rand(-20, window.innerHeight),
    size: rand(...theme.size),
    speed: rand(...theme.speed),
    swayAmp: rand(...theme.sway),
    swayFreq: rand(0.008, 0.025),
    phase: rand(0, Math.PI * 2),
    rot: rand(0, Math.PI * 2),
    rotSpeed: rand(-0.02, 0.02),
    colorIdx: Math.floor(Math.random() * theme.colors.length),
    kind: theme.kinds[Math.floor(Math.random() * theme.kinds.length)],
  }
}

/** 目标粒子数 = 季节基准数 × 密度倍率（下限 4，防滑到看不见） */
function targetCount(theme: SeasonTheme): number {
  return Math.max(4, Math.round(theme.count * (props.density || 1)))
}

function rebuild() {
  const canvas = canvasEl.value
  if (!canvas) return
  const theme = SEASON_THEMES[props.season as Exclude<SeasonKind, 'off'>]
  if (!theme) { particles = []; return }
  particles = Array.from({ length: targetCount(theme) }, () => spawn(theme, window.innerWidth, false))
}

/** 密度滑条实时增减（不重建已有粒子，避免画面重置闪烁） */
function syncDensity() {
  const theme = SEASON_THEMES[props.season as Exclude<SeasonKind, 'off'>]
  if (!theme) return
  const target = targetCount(theme)
  if (target > particles.length) {
    for (let i = particles.length; i < target; i++) {
      particles.push(spawn(theme, window.innerWidth, false))
    }
  } else if (target < particles.length) {
    particles.length = target
  }
}

function drawParticle(p: Particle, theme: SeasonTheme) {
  const c = ctx!
  const color = props.color || theme.colors[p.colorIdx]
  c.save()
  c.translate(p.x0 + Math.sin(p.phase) * p.swayAmp, p.y)
  c.rotate(p.rot)
  c.fillStyle = color
  c.strokeStyle = color
  if (p.kind === 'snow') {
    if (p.size < 3.5) {
      c.beginPath()
      c.arc(0, 0, p.size, 0, Math.PI * 2)
      c.fill()
    } else {
      // 六向雪花晶体：主辐条 + 分叉
      c.lineWidth = 1.4
      for (let i = 0; i < 6; i++) {
        const a = (Math.PI / 3) * i
        const dx = Math.cos(a) * p.size, dy = Math.sin(a) * p.size
        c.beginPath()
        c.moveTo(0, 0)
        c.lineTo(dx, dy)
        c.moveTo(dx * 0.55, dy * 0.55)
        c.lineTo(dx * 0.8, dy * 0.55 - p.size * 0.18)
        c.moveTo(dx * 0.55, dy * 0.55)
        c.lineTo(dx * 0.8, dy * 0.55 + p.size * 0.18)
        c.stroke()
      }
    }
  } else if (p.kind === 'maple') {
    // 枫叶：五裂锯齿轮廓（归一化坐标按 size 缩放）+ 叶柄 + 三主脉
    const s = p.size
    c.beginPath()
    MAPLE_POINTS.forEach(([mx, my], i) => {
      const px = mx * s, py = my * s
      if (i === 0) c.moveTo(px, py)
      else c.lineTo(px, py)
    })
    c.closePath()
    c.fill()
    c.lineWidth = Math.max(1, s * 0.07)
    c.strokeStyle = color
    c.beginPath()
    c.moveTo(0, s * 0.3)          // 叶柄
    c.lineTo(0, s * 0.78)
    c.stroke()
    c.lineWidth = 1
    c.strokeStyle = 'rgba(0,0,0,0.16)'
    for (const [tx, ty] of [[0, -0.9], [0.5, -0.4], [-0.5, -0.4]]) {
      c.beginPath()
      c.moveTo(0, s * 0.26)
      c.lineTo(tx * s, ty * s)
      c.stroke()
    }
  } else if (p.kind === 'flower') {
    // 五瓣小花：5 个椭圆花瓣 + 花芯
    for (let i = 0; i < 5; i++) {
      const a = (Math.PI / 5) * 2 * i
      c.beginPath()
      c.ellipse(Math.cos(a) * p.size * 0.62, Math.sin(a) * p.size * 0.62,
                p.size * 0.52, p.size * 0.3, a, 0, Math.PI * 2)
      c.fill()
    }
    c.fillStyle = '#fde68a'
    c.beginPath()
    c.arc(0, 0, p.size * 0.26, 0, Math.PI * 2)
    c.fill()
  } else if (p.kind === 'petal') {
    c.beginPath()
    c.ellipse(0, 0, p.size * 0.72, p.size * 0.38, 0, 0, Math.PI * 2)
    c.fill()
  } else {
    // 叶子：两条二次曲线构成尖椭圆 + 中脉
    const s = p.size
    c.beginPath()
    c.moveTo(0, -s)
    c.quadraticCurveTo(s * 0.62, -s * 0.25, 0, s)
    c.quadraticCurveTo(-s * 0.62, -s * 0.25, 0, -s)
    c.fill()
    c.lineWidth = 1
    c.strokeStyle = 'rgba(0,0,0,0.18)'
    c.beginPath()
    c.moveTo(0, -s * 0.85)
    c.lineTo(0, s * 0.85)
    c.stroke()
  }
  c.restore()
}

function frame(ts: number) {
  const canvas = canvasEl.value
  if (!ctx || !canvas) return
  const theme = SEASON_THEMES[props.season as Exclude<SeasonKind, 'off'>]
  if (!theme) return
  const dt = Math.min(48, lastTs ? ts - lastTs : 16)
  lastTs = ts
  const k = dt / 16.67
  const h = window.innerHeight, w = window.innerWidth
  ctx.clearRect(0, 0, canvas.width, canvas.height)
  for (const p of particles) {
    p.y += p.speed * k
    p.phase += p.swayFreq * k
    p.rot += p.rotSpeed * k
    if (p.y > h + 30) {
      Object.assign(p, spawn(theme, w, true))
    }
    drawParticle(p, theme)
  }
  rafId = requestAnimationFrame(frame)
}

function resizeCanvas() {
  const canvas = canvasEl.value
  if (!canvas || !ctx) return
  const dpr = window.devicePixelRatio || 1
  canvas.width = window.innerWidth * dpr
  canvas.height = window.innerHeight * dpr
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
}

function start() {
  stop()
  const canvas = canvasEl.value
  if (!canvas || props.season === 'off') return
  ctx = canvas.getContext('2d')
  if (!ctx) return
  resizeCanvas()
  rebuild()
  lastTs = 0
  rafId = requestAnimationFrame(frame)
}

function stop() {
  if (rafId !== null) {
    cancelAnimationFrame(rafId)
    rafId = null
  }
}

// flush:'post'：season 变化时 v-if 重建 <canvas>，必须等 DOM 落定后再取
// canvasEl 启动引擎（pre-flush 会拿到旧元素/null，画布停在默认 300×150 且不画）
watch(() => props.season, () => start(), { flush: 'post' })
watch(() => props.density, () => syncDensity())
watch(() => props.color, () => { /* 绘制时实时读取，无需重建 */ })

onMounted(() => {
  window.addEventListener('resize', resizeCanvas)
  start()
})
onUnmounted(() => {
  window.removeEventListener('resize', resizeCanvas)
  stop()
})
</script>

<style scoped>
.season-effects {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 1900;
}
</style>
