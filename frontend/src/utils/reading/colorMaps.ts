export type ReadingColorMap = 'grayscale' | 'pet-hot'

// PET-Heat control points used by 3D Slicer; interpolation affects display only.
// https://github.com/Slicer/Slicer/blob/main/Libs/MRML/Core/vtkMRMLPETProceduralColorNode.cxx
const heatPoints = [
  [0, 0, 0, 0], [35, .36, 0, 0], [38, .5, 0, 0],
  [50, .7, .1, 0], [70, .7, .5, 0], [87, 1, 1, 0], [255, 1, 1, 1],
] as const

export const PET_HEAT_COLORS = new Uint8Array(256 * 3)
for (let value = 0, segment = 0; value < 256; value++) {
  while (segment < heatPoints.length - 2 && value > heatPoints[segment + 1]![0]) segment++
  const left = heatPoints[segment]!, right = heatPoints[segment + 1]!
  const t = (value - left[0]) / (right[0] - left[0])
  for (let channel = 0; channel < 3; channel++) {
    PET_HEAT_COLORS[value * 3 + channel] = Math.round(255 * (left[channel + 1]! * (1 - t) + right[channel + 1]! * t))
  }
}
