export interface DoctorCsvBatch { content: string; line_offset: number; row_count: number }

/** Preserve quoted newlines and physical CSV line numbers while bounding each request. */
export function splitDoctorCsv(content: string, batchSize = 50): DoctorCsvBatch[] {
  const records: { start: number; end: number; line: number }[] = []
  let quoted = false, fieldStart = true, start = 0, line = 1, startLine = 1
  for (let index = 0; index < content.length; index++) {
    const char = content[index]
    if (char === '"') {
      if (quoted && content[index + 1] === '"') index++
      else if (quoted) quoted = false
      else if (fieldStart) { quoted = true; fieldStart = false }
    } else if (char === '\r' || char === '\n') {
      if (char === '\r' && content[index + 1] === '\n') index++
      line++
      if (!quoted) { records.push({ start, end: index + 1, line: startLine }); start = index + 1; startLine = line; fieldStart = true }
    } else if (!quoted) fieldStart = char === ','
  }
  if (start < content.length) records.push({ start, end: content.length, line: startLine })
  const header = records.shift()
  if (!header) return []
  const headerText = content.slice(header.start, header.end).replace(/[\r\n]+$/, '') + '\n'
  const rows = records.filter(record => content.slice(record.start, record.end).replace(/[\r\n]/g, '').length > 0)
  if (rows.length > 5000) throw new Error('每个文件最多 5000 位医生')
  const batches: DoctorCsvBatch[] = []
  for (let index = 0; index < rows.length; index += batchSize) {
    const part = rows.slice(index, index + batchSize)
    const first = part[0]!, last = part[part.length - 1]!
    batches.push({ content: headerText + content.slice(first.start, last.end), line_offset: first.line - 2, row_count: part.length })
  }
  return batches
}
