/**
 * @file main.ts
 * @description 前端应用初始化与启动入口
 *
 * 职责：
 * 1. 实例化 Vue 根应用，并挂载至 index.html 的 `#app` 节点；
 * 2. 注入 Element Plus。界面语言由 ElConfigProvider 按浏览器选择提供，默认英文；
 * 3. 注册 Vue Router (HTML5 History 路由)；
 * 4. 注册 Vue Query (TanStack Query)，配置全局数据缓存保鲜（staleTime）；
 * 5. 导入 Apple / Craft 润白精密设计系统的全局样式 (style.css)。
 */

import { createApp } from "vue";
import {
  ElAlert,
  ElButton,
  ElCard,
  ElCheckbox,
  ElConfigProvider,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElLoading,
  ElProgress,
  ElRadioButton,
  ElRadioGroup,
  ElSwitch,
  ElTag,
  ElTree,
} from "element-plus";
import "element-plus/es/components/base/style/css";
import "element-plus/es/components/alert/style/css";
import "element-plus/es/components/button/style/css";
import "element-plus/es/components/card/style/css";
import "element-plus/es/components/checkbox/style/css";
import "element-plus/es/components/dialog/style/css";
import "element-plus/es/components/form/style/css";
import "element-plus/es/components/form-item/style/css";
import "element-plus/es/components/input/style/css";
import "element-plus/es/components/input-number/style/css";
import "element-plus/es/components/loading/style/css";
import "element-plus/es/components/message/style/css";
import "element-plus/es/components/message-box/style/css";
import "element-plus/es/components/notification/style/css";
import "element-plus/es/components/progress/style/css";
import "element-plus/es/components/radio-button/style/css";
import "element-plus/es/components/radio-group/style/css";
import "element-plus/es/components/switch/style/css";
import "element-plus/es/components/tag/style/css";
import "element-plus/es/components/tree/style/css";
import { VueQueryPlugin, QueryClient } from "@tanstack/vue-query";
import App from "./App.vue";
import router from "./router";
import "./style.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10 * 1000, // 10秒内数据视为新鲜，切标签页不触发重复网络请求
      gcTime: 5 * 60 * 1000, // 5分钟无引用时清理缓存
      refetchOnWindowFocus: false, // 窗口聚焦不盲目重刷
      retry: 1,
    },
  },
});

const app = createApp(App);

app.use(VueQueryPlugin, { queryClient });

// 按需注册全项目实际使用的 16 个 Element Plus 组件与指令，避免打包整库 1.27 MB。
for (const comp of [
  ElAlert,
  ElButton,
  ElCard,
  ElCheckbox,
  ElConfigProvider,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElProgress,
  ElRadioButton,
  ElRadioGroup,
  ElSwitch,
  ElTag,
  ElTree,
]) {
  app.use(comp);
}
app.use(ElLoading);

// 注册路由中枢
app.use(router);

// 挂载 DOM
app.mount("#app");
