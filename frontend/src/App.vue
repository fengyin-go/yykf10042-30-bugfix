<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">航标巡检调度中心</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">接收巡检任务请求，分配可过期的航道巡检租约并核对完成回执与设备状态上报。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "航标登记", path: "/beacon" }, { label: "航段划分", path: "/waterway" }, { label: "巡检路线", path: "/route" }, { label: "巡检排期", path: "/schedule" }, { label: "船员档案", path: "/crew" }, { label: "巡检报告", path: "/inspection" }, { label: "维修记录", path: "/maintenance" }, { label: "故障上报", path: "/fault" }, { label: "调查清单", path: "/investigations" }, { label: "备件管理", path: "/sparepart" }, { label: "气象记录", path: "/weather" }, { label: "船舶轨迹", path: "/vessel" }, { label: "航行通告", path: "/notice" }, { label: "灯光检测", path: "/light" }, { label: "电源状态", path: "/power" }, { label: "信号测试", path: "/signal" }, { label: "浮标定位", path: "/position" }, { label: "塔台巡检", path: "/tower" }, { label: "电池日志", path: "/battery" }, { label: "太阳能板", path: "/panel" }, { label: "通信检查", path: "/commcheck" }]
</script>
