import type { ReadingVolume, Vec3 } from './types'
import { PET_HEAT_COLORS, type ReadingColorMap } from './colorMaps'

const dot = (a: number[], b: number[]) => a.reduce((sum, value, axis) => sum + value * b[axis], 0)
const directionName = (direction: number[]) => {
  const names = [['R', 'L'], ['A', 'P'], ['I', 'S']]
  return direction.map((value, axis) => ({ value, axis })).sort((a, b) => Math.abs(b.value) - Math.abs(a.value))
    .filter(item => Math.abs(item.value) > 0.25).map(item => names[item.axis][item.value > 0 ? 1 : 0]).join('')
}

/** Project native LPS coordinates onto the radiological plane used by the CPU canvas. */
export function sliceGeometry(data: ReadingVolume) {
  const normal = data.direction.slice(6, 9) as Vec3
  const dominant = normal.map(Math.abs).indexOf(Math.max(...normal.map(Math.abs)))
  const preferred = dominant === 0 ? 1 : -1
  if (normal[dominant] * preferred < 0) for (let axis = 0; axis < 3; axis++) normal[axis] *= -1
  let up: Vec3 = dominant === 2 ? [0, -1, 0] : [0, 0, 1]
  const projection = dot(up, normal)
  up = up.map((value, axis) => value - projection * normal[axis]) as Vec3
  const norm = Math.hypot(...up)
  up = up.map(value => value / norm) as Vec3
  const right: Vec3 = [up[1] * normal[2] - up[2] * normal[1], up[2] * normal[0] - up[0] * normal[2], up[0] * normal[1] - up[1] * normal[0]]
  const x = data.direction.slice(0, 3), y = data.direction.slice(3, 6)
  const a = dot(x, right) * data.spacing[0], b = -dot(x, up) * data.spacing[0]
  const c = dot(y, right) * data.spacing[1], d = -dot(y, up) * data.spacing[1]
  return {
    a, b, c, d,
    width: Math.abs(a) * data.dimensions[0] + Math.abs(c) * data.dimensions[1],
    height: Math.abs(b) * data.dimensions[0] + Math.abs(d) * data.dimensions[1],
    title: ['矢状位', '冠状位', '轴位'][dominant] + (Math.abs(normal[dominant]) < 0.999 ? ' · 斜位' : ''),
    top: directionName(up), bottom: directionName(up.map(value => -value)),
    right: directionName(right), left: directionName(right.map(value => -value)),
  }
}

// Pack final colors once per display configuration. A hot-color slice used to perform
// three channel blends for every visible mask at every pixel on the UI thread.
// At most four small palettes are retained; pixels and mask volumes are never cached here.
const packedPalettes = new Map<string, Uint32Array>()
const opaqueBlack = new Uint32Array(new Uint8ClampedArray([0, 0, 0, 255]).buffer)[0]
function packedPalette(colors: (number[] | undefined)[], alpha: number, colorMap: ReadingColorMap, independent: boolean) {
  const key = JSON.stringify([colors, alpha, colorMap, independent])
  let palette = packedPalettes.get(key)
  if (palette) { packedPalettes.delete(key); packedPalettes.set(key, palette); return palette }
  const states = independent ? 1 << colors.length : colors.length
  const bytes = new Uint8ClampedArray(states * 256 * 4)
  const heat = colorMap === 'pet-hot' ? PET_HEAT_COLORS : undefined, inverse = 1 - alpha
  for (let state = 0; state < states; state++) for (let gray = 0; gray < 256; gray++) {
    const offset = (state * 256 + gray) * 4
    bytes[offset] = heat ? heat[gray * 3] : gray
    bytes[offset + 1] = heat ? heat[gray * 3 + 1] : gray
    bytes[offset + 2] = heat ? heat[gray * 3 + 2] : gray
    const blend = (color: number[]) => { for (let channel = 0; channel < 3; channel++) bytes[offset + channel] = bytes[offset + channel] * inverse + color[channel] * alpha }
    if (independent) { for (let layer = 0; layer < colors.length; layer++) if (state & (1 << layer)) blend(colors[layer]!) }
    else if (colors[state]) blend(colors[state]!)
    bytes[offset + 3] = 255
  }
  palette = new Uint32Array(bytes.buffer); packedPalettes.set(key, palette)
  while (packedPalettes.size > 4) packedPalettes.delete(packedPalettes.keys().next().value!)
  return palette
}

/** Write only the current native slice. Pan/zoom continues to reuse its existing raster. */
export function rasterizeSlice(data: ReadingVolume, rgba: Uint8ClampedArray, center: number, width: number, opacity: number, visibleZones: string[], visibleMaskIds?: string[], maskColors?: Record<string, string>, colorMap: ReadingColorMap = 'grayscale') {
  const lower = center - Math.max(0.001, width) / 2, gain = 255 / Math.max(0.001, width)
  const lookup = colorMap === 'pet-hot' ? PET_HEAT_COLORS : null
  const alpha = Math.max(0, Math.min(1, opacity)), grayAlpha = 1 - alpha
  const zones = ['', 'wg', 'pz', 'tz'], colors = [[0, 0, 0], [48, 194, 153], [73, 160, 255], [244, 177, 57]]
  for (let label = 1; label <= 3; label++) {
    const hex = maskColors?.[zones[label]]?.replace('#', '')
    if (hex && /^[0-9a-f]{6}$/i.test(hex)) { const n = parseInt(hex, 16); colors[label] = [n >> 16 & 255, n >> 8 & 255, n & 255] }
  }
  const showWhole = visibleZones.includes('wg')
  const palette = colors.map((color, label) => label > 0 && (showWhole || visibleZones.includes(zones[label]))
    ? visibleZones.includes(zones[label]) ? color : colors[1] : undefined)
  const layers = (data.labels ? [] : data.maskLayers ?? []).filter(layer => !visibleMaskIds || visibleMaskIds.includes(layer.id)).map((layer, i) => {
    const value = (maskColors?.[layer.id] ?? ['#30c299','#49a0ff','#f4b139','#d66ba0','#9b82ed'][i % 5]).replace('#', '')
    const parsed = /^[0-9a-f]{6}$/i.test(value) ? parseInt(value, 16) : 0x49a0ff
    return { pixels: layer.pixels, color: [parsed >> 16 & 255, parsed >> 8 & 255, parsed & 255] }
  })
  if (rgba.byteOffset % 4 === 0 && layers.length <= 8) {
    const pixels = data.pixels, output = new Uint32Array(rgba.buffer, rgba.byteOffset, pixels.length)
    const table = packedPalette(data.labels && alpha > 0 ? palette : layers.map(layer => layer.color), alpha, colorMap, !data.labels || alpha === 0)
    if (data.labels && alpha > 0) {
      const labels = data.labels
      for (let i = 0; i < pixels.length; i++) {
        const gray = Math.max(0, Math.min(255, Math.round((pixels[i] - lower) * gain)))
        output[i] = Number.isNaN(gray) ? opaqueBlack : table[(labels[i] <= 3 ? labels[i] : 0) * 256 + gray]
      }
    } else if (!layers.length || alpha === 0) {
      for (let i = 0; i < pixels.length; i++) {
        const gray = Math.max(0, Math.min(255, Math.round((pixels[i] - lower) * gain)))
        output[i] = Number.isNaN(gray) ? opaqueBlack : table[gray]
      }
    } else {
      for (let i = 0; i < pixels.length; i++) {
        let state = 0
        for (let layer = 0; layer < layers.length; layer++) if (layers[layer].pixels[i]) state |= 1 << layer
        const gray = Math.max(0, Math.min(255, Math.round((pixels[i] - lower) * gain)))
        output[i] = table[state * 256 + (Number.isNaN(gray) ? 0 : gray)]
      }
    }
    return
  }
  for (let index = 0, offset = 0; index < data.pixels.length; index++, offset += 4) {
    const gray = Math.max(0, Math.min(255, Math.round((data.pixels[index] - lower) * gain)))
    const tableOffset = gray * 3
    const red = lookup ? lookup[tableOffset] : gray
    const green = lookup ? lookup[tableOffset + 1] : gray
    const blue = lookup ? lookup[tableOffset + 2] : gray
    const color = data.labels && alpha > 0 ? palette[data.labels[index]] : undefined
    rgba[offset] = color ? red * grayAlpha + color[0] * alpha : red
    rgba[offset + 1] = color ? green * grayAlpha + color[1] * alpha : green
    rgba[offset + 2] = color ? blue * grayAlpha + color[2] * alpha : blue
    for (const layer of layers) if (layer.pixels[index]) {
      rgba[offset] = rgba[offset] * grayAlpha + layer.color[0] * alpha
      rgba[offset + 1] = rgba[offset + 1] * grayAlpha + layer.color[1] * alpha
      rgba[offset + 2] = rgba[offset + 2] * grayAlpha + layer.color[2] * alpha
    }
    rgba[offset + 3] = 255
  }
}
