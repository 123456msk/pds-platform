import type { ReadingImage, ReadingSource } from '../../api/reading'

/** Explicit worker payload: Vue-proxied geometry/catalog metadata must stay on the UI side. */
export function readingImageTransport(image: ReadingImage): ReadingImage {
  return {url:image.url,file:image.file,dicomFiles:image.dicomFiles?Array.from(image.dicomFiles):undefined,name:image.name,shape:Array.from(image.shape),spacing:Array.from(image.spacing),volume_count:image.volume_count,byte_size:image.byte_size,decoded_byte_size:image.decoded_byte_size}
}
export function readingSourceTransport(source: ReadingSource): ReadingSource {
  return {id:source.id,label:source.label,kind:source.kind,stage:source.stage,series_id:source.series_id,job_id:source.job_id,job_no:source.job_no,review_status:source.review_status,is_current:source.is_current,editable:source.editable,image:readingImageTransport(source.image),masks:source.masks.map(mask=>({...readingImageTransport(mask),zone:mask.zone,id:mask.id,label:mask.label,color:mask.color}))}
}
