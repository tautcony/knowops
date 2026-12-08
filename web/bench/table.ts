/** Aligned console table shared by the benches. */
export interface Column<T> {
  header: string
  /** Left-align the cell; numbers are right-aligned by default. */
  left?: boolean
  value: (row: T) => string
}

/**
 * Print rows as a table whose column widths follow the widest cell, so the
 * output stays aligned for every node count and for optional MB suffixes.
 */
export function printTable<T>(columns: Column<T>[], rows: T[]): void {
  const cells = rows.map((row) => columns.map((column) => column.value(row)))
  const widths = columns.map((column, c) =>
    Math.max(column.header.length, ...cells.map((row) => row[c].length)),
  )
  const format = (values: string[]): string =>
    values
      .map((value, c) => (columns[c].left ? value.padEnd(widths[c]) : value.padStart(widths[c])))
      .join('  ')

  console.log(format(columns.map((column) => column.header)))
  console.log(widths.map((width) => '-'.repeat(width)).join('  '))
  for (const row of cells) console.log(format(row))
}
