<script setup lang="ts">
/**
 * @file EngineTuningPanel.vue
 * @description 上传引擎参数控制台（单表驱动，由后端 engine_schema 自动生成表单与中文说明）
 */
import { computed, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { fetchSettings, saveSettings } from "../api";
import { t } from "../i18n";
import type { EngineParamSpec, UploadConfig } from "../types";

defineOptions({ name: "EngineTuningPanel" });

const emit = defineEmits<{
  "update:dirty": [value: boolean];
  saved: [];
}>();

const loading = ref(false);
const saving = ref(false);
const schema = ref<EngineParamSpec[]>([]);
const form = ref<Record<string, string | number>>({});
const savedSnapshot = ref("");
const currentConfig = ref<UploadConfig | null>(null);

const isDirty = computed(() => JSON.stringify(form.value) !== savedSnapshot.value);

const groups = computed(() => {
  const map = new Map<string, { group: string; label: string; items: EngineParamSpec[] }>();
  for (const item of schema.value) {
    let entry = map.get(item.group);
    if (!entry) {
      entry = { group: item.group, label: item.group_label, items: [] };
      map.set(item.group, entry);
    }
    entry.items.push(item);
  }
  return Array.from(map.values());
});

function syncDirty() {
  emit("update:dirty", isDirty.value);
}

async function load(force = false) {
  loading.value = true;
  try {
    const data = await fetchSettings(force);
    currentConfig.value = data;
    schema.value = data.engine_schema || [];
    const nextForm: Record<string, string | number> = {};
    for (const spec of schema.value) {
      const val = data.engine?.[spec.key];
      nextForm[spec.key] = val !== undefined ? val : spec.default;
    }
    form.value = nextForm;
    savedSnapshot.value = JSON.stringify(nextForm);
    syncDirty();
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : t("engine.loadFailed"));
  } finally {
    loading.value = false;
  }
}

function resetDefaults() {
  const nextForm: Record<string, string | number> = {};
  for (const spec of schema.value) {
    nextForm[spec.key] = spec.default;
  }
  form.value = nextForm;
  syncDirty();
  ElMessage.info(t("engine.resetDone"));
}

async function onSave() {
  if (saving.value) return;
  saving.value = true;
  try {
    const latest = await fetchSettings(true);
    const payload: UploadConfig = {
      ...latest,
      engine: { ...form.value },
    };
    const saved = await saveSettings(payload);
    currentConfig.value = saved;
    if (saved.engine) {
      const nextForm: Record<string, string | number> = {};
      for (const spec of schema.value) {
        const val = saved.engine[spec.key];
        nextForm[spec.key] = val !== undefined ? val : spec.default;
      }
      form.value = nextForm;
      savedSnapshot.value = JSON.stringify(nextForm);
    } else {
      savedSnapshot.value = JSON.stringify(form.value);
    }
    syncDirty();
    emit("saved");
    ElMessage.success(t("engine.saved"));
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : t("engine.saveFailed"));
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  void load(false);
});

defineExpose({
  submit: onSave,
  load,
  saving,
  dirty: isDirty,
});
</script>

<template>
  <div class="engine-tuning-root">
    <div class="engine-header-card">
      <div>
        <h2 class="engine-title">{{ t("engine.title") }}</h2>
        <p class="engine-subtitle">
          {{ t("engine.subtitle") }}
        </p>
      </div>
      <div class="engine-actions">
        <button type="button" class="cancel-pill-btn" :disabled="loading || saving" @click="resetDefaults">
          {{ t("engine.reset") }}
        </button>
        <button type="button" class="save-pill-btn" :disabled="loading || saving || !isDirty" @click="onSave">
          {{ saving ? t("engine.saving") : t("engine.save") }}
        </button>
      </div>
    </div>

    <div v-if="loading && !groups.length" class="engine-loading">{{ t("engine.loading") }}</div>

    <div v-for="grp in groups" :key="grp.group" class="engine-group-card">
      <div class="engine-group-title">{{ grp.label }}</div>
      <div class="engine-param-grid">
        <div v-for="spec in grp.items" :key="spec.key" class="engine-param-item">
          <div class="param-head">
            <div class="param-title-row">
              <span class="param-label">{{ spec.label }}</span>
              <code class="param-key">{{ spec.key }}</code>
            </div>
            <span class="param-default-badge">
              {{ t("engine.defaultBadge", { value: `${spec.default}${spec.unit ? ` ${spec.unit}` : ""}` }) }}
            </span>
          </div>

          <p class="param-desc">{{ spec.description }}</p>
          <p v-if="spec.warning" class="param-warn">{{ t("engine.notice", { text: spec.warning }) }}</p>

          <div class="param-control-row">
            <select
              v-if="spec.kind === 'select'"
              v-model="form[spec.key]"
              class="field-input"
              @change="syncDirty"
            >
              <option v-for="opt in spec.options" :key="opt.value" :value="opt.value">
                {{ opt.label }}
              </option>
            </select>

            <div v-else class="param-number-wrap">
              <input
                v-model.number="form[spec.key]"
                type="number"
                class="field-input"
                :min="spec.min ?? undefined"
                :max="spec.max ?? undefined"
                @input="syncDirty"
              />
              <span v-if="spec.unit" class="param-unit">{{ spec.unit }}</span>
              <span v-if="spec.min !== null && spec.max !== null" class="param-range">
                {{ t("engine.range", { min: spec.min, max: spec.max }) }}
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.engine-tuning-root {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 20px 24px 36px;
  max-width: 980px;
}

.engine-header-card,
.engine-group-card {
  background: #ffffff;
  border: 1px solid rgba(0, 0, 0, 0.06);
  border-radius: 14px;
  padding: 18px 20px;
}

.engine-header-card {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
}

.engine-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: #111827;
}

.engine-subtitle {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: #6b7280;
}

.engine-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.engine-group-title {
  font-size: 13px;
  font-weight: 600;
  color: #1f2937;
  margin-bottom: 12px;
  padding-bottom: 8px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.05);
}

.engine-param-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr));
  gap: 12px;
}

.engine-param-item {
  background: #f9fafb;
  border: 1px solid rgba(0, 0, 0, 0.05);
  border-radius: 10px;
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.param-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.param-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.param-label {
  font-size: 13px;
  font-weight: 600;
  color: #111827;
}

.param-key {
  font-size: 11px;
  color: #6b7280;
  background: rgba(0, 0, 0, 0.04);
  padding: 1px 5px;
  border-radius: 4px;
}

.param-default-badge {
  font-size: 11px;
  color: #28995a;
  background: rgba(40, 153, 90, 0.1);
  padding: 2px 7px;
  border-radius: 9999px;
  white-space: nowrap;
}

.param-desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: #4b5563;
}

.param-warn {
  margin: 0;
  font-size: 11px;
  line-height: 1.45;
  color: #b45309;
  background: rgba(245, 158, 11, 0.08);
  padding: 5px 8px;
  border-radius: 6px;
}

.param-control-row {
  margin-top: auto;
  padding-top: 2px;
}

.param-number-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
}

.param-number-wrap .field-input {
  max-width: 120px;
}

.param-unit {
  font-size: 12px;
  color: #374151;
}

.param-range {
  font-size: 11px;
  color: #9ca3af;
}

.field-input {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  font-size: 13px;
  background: #ffffff;
  border: 1px solid rgba(0, 0, 0, 0.12);
  border-radius: 8px;
  color: #111827;
  outline: none;
}

.field-input:focus {
  border-color: #28995a;
}

.save-pill-btn {
  padding: 7px 14px;
  border: 0;
  border-radius: 9999px;
  background: #28995a;
  color: #ffffff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}

.save-pill-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.cancel-pill-btn {
  padding: 7px 14px;
  border: 1px solid rgba(0, 0, 0, 0.12);
  border-radius: 9999px;
  background: #ffffff;
  color: #374151;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

.engine-loading {
  font-size: 13px;
  color: #6b7280;
  padding: 12px 0;
}
</style>
