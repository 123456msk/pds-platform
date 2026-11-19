import type { ReadingPixels, Vec3 } from './types'

export const DEFAULT_PIXEL_BUDGET = 128 * 1024 * 1024
export const DEFAULT_TEXTURE_DIMENSION = 2048

/** Reduce the finest physical axes first, retaining a truthful voxel-to-world transform. */
export function planSampling(dimensions: Vec3, spacing: Vec3, bytesPerVoxel: number, budget: number, maxDimension: number): Vec3 {
  const strides: Vec3 = [1, 1, 1]
  const shape = () => dimensions.map((size, axis) => Math.ceil(size / strides[axis]))
  for (let axis = 0; axis < 3; axis++) while (Math.ceil(dimensions[axis] / strides[axis]) > maxDimension) strides[axis] *= 2
  while (shape().reduce((a, b) => a * b, bytesPerVoxel) > budget) {
    const candidates = [0, 1, 2].filter(axis => Math.ceil(dimensions[axis] / strides[axis]) > 1)
    if (!candidates.length) break
    candidates.sort((a, b) => spacing[a] * strides[a] - spacing[b] * strides[b])
    strides[candidates[0]] *= 2
  }
  return strides
}

export function intensityRange(pixels: ReadingPixels) {
  let min = Infinity, max = -Infinity
  const finite = Number.isFinite
  const samples: number[] = []
  const step = Math.max(1, Math.floor(pixels.length / 16000))
  for (let i = 0; i < pixels.length; i++) {
    const value = pixels[i]
    if (!finite(value)) { pixels[i] = 0; continue }
    if (value < min) min = value
    if (value > max) max = value
    if (i % step === 0 && value !== 0) samples.push(value)
  }
  samples.sort((a, b) => a - b)
  if (!Number.isFinite(min)) min = max = 0
  return { min, max, windowLow: samples[Math.floor(samples.length * 0.01)] ?? min, windowHigh: samples[Math.floor(samples.length * 0.99)] ?? max }
}
