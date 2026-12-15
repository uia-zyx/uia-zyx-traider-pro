<script setup lang="ts">
/**
 * Application root: skip link + the shell + the global toast/confirm hosts.
 */
import AppShell from '@/components/shell/AppShell.vue'
</script>

<template>
  <a class="skip-link" href="#main-content">Перейти к содержимому</a>
  <AppShell />
</template>
