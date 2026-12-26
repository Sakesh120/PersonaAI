const STOP_WORDS = new Set([
  "about", "after", "again", "also", "and", "are", "because", "been", "before",
  "being", "but", "can", "could", "did", "does", "for", "from", "have", "her",
  "here", "him", "his", "how", "into", "its", "just", "like", "more", "most",
  "not", "our", "out", "please", "should", "that", "the", "their", "them",
  "then", "there", "these", "they", "this", "those", "through", "under", "very",
  "was", "were", "what", "when", "where", "which", "who", "why", "will", "with",
  "would", "you", "your",
]);

export function tokenize(value: string): string[] {
  return [...new Set(
    value.toLowerCase().match(/[\p{L}\p{N}]{2,}/gu)
      ?.filter((word) => !STOP_WORDS.has(word))
      .map((word) => word.length > 5 && word.endsWith("ing")
        ? word.slice(0, -3)
        : word.length > 4 && word.endsWith("ies")
          ? `${word.slice(0, -3)}y`
          : word.length > 4 && word.endsWith("ed")
            ? word.slice(0, -2)
            : word.length > 3 && word.endsWith("s")
              ? word.slice(0, -1)
              : word) ?? []
  )];
}

export function cosineSimilarity(left: number[], right: number[]): number {
  if (!left.length || left.length !== right.length) return 0;
  const dot = left.reduce((sum, value, index) => sum + value * right[index], 0);
  const leftNorm = Math.sqrt(left.reduce((sum, value) => sum + value * value, 0));
  const rightNorm = Math.sqrt(right.reduce((sum, value) => sum + value * value, 0));
  return leftNorm && rightNorm ? dot / (leftNorm * rightNorm) : 0;
}
