export function formatPatientAge(age: number | null | undefined): string {
  return age == null ? '未填写' : `${age} 岁`
}
