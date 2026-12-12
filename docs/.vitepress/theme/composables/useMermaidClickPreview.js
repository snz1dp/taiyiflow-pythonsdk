import { onMounted, onUnmounted } from 'vue'

export function useMermaidClickPreview(onPreview) {
  function handleClick(e) {
    const target = e.target
    const mermaidContainer = target.closest?.('.mermaid')
    if (!mermaidContainer) return

    const svg = mermaidContainer.querySelector('svg')
    if (!svg) return

    e.preventDefault()
    e.stopPropagation()
    onPreview(svg)
  }

  onMounted(() => {
    document.addEventListener('click', handleClick)
  })

  onUnmounted(() => {
    document.removeEventListener('click', handleClick)
  })
}
