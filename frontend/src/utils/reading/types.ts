export type Vec3 = [number, number, number]
export type ReadingPixels = Uint8Array | Int16Array | Uint16Array | Float32Array | Float64Array
export interface ReadingProbe {
  sourceId: string
  planeTitle: string
  axis: 0 | 1 | 2
  ijk: Vec3
  worldLps: Vec3
  value: number | null
  spacing: number
  windowCenter: number
  windowWidth: number
  frameIndex: number
  inside: boolean
  hovered?: boolean
  positionLabel: 'S' | 'A' | 'L'
  positionMm: number
  headToFoot?: { index: number; count: number } | null
  headToFootAxis?: 0 | 1 | 2
}
export interface ReadingPreview {
  originalDimensions: Vec3
  displayDimensions: Vec3
  strides: Vec3
  reason: string
}

/** Geometry uses LPS mm. Slice planes order the two remaining original axes, then the sliced axis. */
export interface ReadingVolume {
  spatialVerified?: boolean
  dimensions: Vec3
  originalDimensions: Vec3
  spacing: Vec3
  origin: Vec3
  direction: [number, number, number, number, number, number, number, number, number]
  pixels: ReadingPixels
  labels?: Uint8Array
  maskLayers?: { id: string; pixels: Uint8Array }[]
  mode: 'volume' | 'slice'
  frameIndex: number
  sliceIndex?: number
  sliceAxis?: 0 | 1 | 2
  preview?: ReadingPreview
  volumeCount: number
  min: number
  max: number
  windowLow: number
  windowHigh: number
}

export interface VolumeRequest {
  image: ReadingFile
  masks: (ReadingFile & { zone: string; id?: string })[]
  examination_id?: number
}

export interface ReadingFile { streamable?: boolean; indexedStaging?: boolean; url?: string; content_id?: string; file?: File; dicomFiles?: File[]; cacheKey?: string; cacheScope?: string }
export interface ReadingLoadOptions {
  previewSlice?: boolean
  mode?: 'volume' | 'slice'
  frameIndex?: number
  sliceIndex?: number
  sliceAxis?: 0 | 1 | 2
  maxPixelBytes?: number
  maxTextureDimension?: number
  nativeSliceIfPreview?: boolean
}

export interface VoxelChange { index: number; label: number }
