<script setup lang="ts">
/**
 * 整页外壳。监控台自己放顶栏、目录坞和设置层，这里只占满视口。
 * Element Plus 的空状态、分页跟着顶栏语言走。
 */
import { ElConfigProvider } from "element-plus";
import { elementLocale } from "./i18n";
</script>

<template>
  <el-config-provider :locale="elementLocale" :z-index="3000">
    <div class="app-shell">
      <main class="main-viewport">
        <router-view v-slot="{ Component }">
          <keep-alive include="MonitorPage">
            <component :is="Component" />
          </keep-alive>
        </router-view>
      </main>
    </div>
  </el-config-provider>
</template>

<style scoped>
.app-shell {
  height: 100dvh;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.main-viewport {
  width: 100%;
  flex: 1;
  min-height: 0;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
</style>

<style>
/* ── 全局弹窗样式：优化为 Apple 浮雕磨砂质感 ── */
.session-overlay {
  position: fixed;
  inset: 0;
  z-index: 2100;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgba(22, 34, 25, 0.28);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
}

.session-modal {
  width: min(560px, 100%);
  max-height: min(90vh, 840px);
  overflow: auto;
  border-radius: var(--radius-xl, 16px);
  box-shadow: 0 24px 64px -12px rgba(18, 30, 20, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.8);
}

</style>
