<script setup>
import DefaultTheme from 'vitepress/theme'
import { ref } from 'vue'
import MermaidLightbox from './components/MermaidLightbox.vue'
import { useMermaidClickPreview } from './composables/useMermaidClickPreview'

const lightboxRef = ref()

useMermaidClickPreview((svg) => {
  lightboxRef.value?.open(svg)
})
</script>

<template>
  <DefaultTheme.Layout />
  <MermaidLightbox ref="lightboxRef" />
</template>
