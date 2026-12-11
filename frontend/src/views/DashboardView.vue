<template>
  <div class="dashboard-view" @click="onDashboardClick">
    <header class="dashboard-header">
      <div class="header-left">
        <div>
          <h1>{{ dashboardStore.activeDashboard?.name ?? 'Dashboard' }}</h1>
          <p>Build the market workspace you want to land on.</p>
        </div>
      </div>
      <div class="header-actions">
        <button class="dash-btn" @click="reload">Refresh</button>
        <button class="dash-btn primary" :class="{ active: dashboardStore.editMode }" @click="toggleEdit">
          {{ dashboardStore.editMode ? 'Done' : 'Edit' }}
        </button>
      </div>
    </header>

    <div class="tab-bar" v-if="dashboardStore.activeDashboard">
      <button
        v-for="tab in dashboardStore.activeDashboard.tabs"
        :key="tab.id"
        class="tab-btn"
        :class="{ active: dashboardStore.activeTabId === tab.id }"
        @click="dashboardStore.setActiveTab(tab.id)"
      >
        <input
          v-if="renamingTabId === tab.id"
          v-model="tabRenameDraft"
          class="tab-input"
          @click.stop
          @keydown.enter="commitTabRename(tab)"
          @keydown.escape="renamingTabId = null"
          @blur="commitTabRename(tab)"
        />
        <span v-else @dblclick.stop="startTabRename(tab)">{{ tab.name }}</span>
      </button>
      <button v-if="dashboardStore.editMode" class="tab-add" @click="dashboardStore.createTab()">+ Tab</button>
      <button
        v-if="dashboardStore.editMode && dashboardStore.activeDashboard.tabs.length > 1 && dashboardStore.activeTab"
        class="tab-add danger"
        @click="dashboardStore.deleteTab(dashboardStore.activeTab.id)"
      >
        Delete Tab
      </button>
    </div>

    <div v-if="dashboardStore.isLoading" class="dashboard-state">Loading dashboard...</div>
    <div v-else-if="dashboardStore.error" class="dashboard-state error">{{ dashboardStore.error }}</div>
    <div v-else-if="!dashboardStore.activeTab" class="dashboard-state">No dashboard tab available.</div>

    <div v-else class="dashboard-body">
      <div v-if="layoutSaveError" class="dashboard-feedback" role="alert">
        <span>{{ layoutSaveError }}</span>
        <button type="button" @click="retryLayoutSave">Retry layout save</button>
        <button type="button" @click="dismissLayoutSaveError">Dismiss</button>
      </div>
      <aside v-if="dashboardStore.editMode" class="widget-catalog">
        <div class="catalog-title">Add Widget</div>
        <button
          v-for="item in widgetCatalog"
          :key="item.type"
          class="catalog-item"
          @click="addWidget(item.type)"
        >
          <span>{{ item.title }}</span>
          <small>{{ item.description }}</small>
        </button>
      </aside>

      <div class="dashboard-scroll">
        <div class="dashboard-canvas" :style="canvasStyle">
          <div v-if="!widgets.length" class="canvas-empty">
            <div>
              <strong>Your dashboard is empty.</strong>
              <span>Enter edit mode and add the first widget.</span>
            </div>
            <button class="dash-btn primary" @click="dashboardStore.setEditMode(true)">Edit Dashboard</button>
          </div>
          <section
            v-for="widget in widgets"
            :key="widget.id"
            class="dashboard-widget"
            :class="{ editing: dashboardStore.editMode }"
            :style="widgetStyle(widget)"
          >
            <div class="widget-header" @pointerdown="startMove($event, widget)">
              <div class="widget-title">
                <div
                  v-if="isLinkableWidget(widget) && (dashboardStore.editMode || widget.config.linkGroup)"
                  class="quick-link-wrap"
                >
                  <button
                    type="button"
                    class="link-dot quick-link-dot"
                    :class="{ unlinked: !widget.config.linkGroup }"
                    :style="widget.config.linkGroup ? { background: linkGroupColor(widget.config.linkGroup) } : undefined"
                    :title="quickLinkTitle(widget)"
                    @click.stop="toggleQuickLinkMenu(widget, $event)"
                    @pointerdown.stop
                  />
                </div>
                {{ widget.title || widgetTitle(widget.widget_type) }}
              </div>
              <div class="widget-tools" v-if="dashboardStore.editMode">
                <button @click.stop="openConfigWidget(widget)">Configure</button>
                <button @click.stop="duplicateWidget(widget)">Copy</button>
                <button class="danger" @click.stop="dashboardStore.deleteWidget(widget.id)">Delete</button>
              </div>
            </div>

            <div class="widget-body" :data-fsize="widget.config.fontSize || undefined" :style="widget.config.fontSize ? { '--wfs': `${widget.config.fontSize}px` } : undefined">
              <DashboardNotesWidget
                v-if="['notes', 'checklist'].includes(widget.widget_type)"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardQuoteWidget
                v-else-if="widget.widget_type === 'quote'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
              />
              <DashboardLineChartWidget
                v-else-if="['simple_chart', 'comparison_chart', 'ratio_chart'].includes(widget.widget_type)"
                :type="widget.widget_type"
                :config="widget.config"
                :override-symbol="LINKABLE_TYPES.includes(widget.widget_type) ? effectiveSymbol(widget) : undefined"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardAdvancedChartWidget
                v-else-if="widget.widget_type === 'advanced_chart'"
                :widget-id="widget.id"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardInstrumentDetailsWidget
                v-else-if="widget.widget_type === 'instrument_details'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
              />
              <DashboardWatchlistWidget
                v-else-if="widget.widget_type === 'watchlist'"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardAlertsWidget
                v-else-if="widget.widget_type === 'alerts'"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardScreenerWidget
                v-else-if="widget.widget_type === 'screener'"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardRadarWidget
                v-else-if="widget.widget_type === 'radar'"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardEconomicCalendarWidget
                v-else-if="widget.widget_type === 'economic_calendar'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardOptionsChainWidget
                v-else-if="widget.widget_type === 'options_chain'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
              />
              <DashboardGexWidget
                v-else-if="widget.widget_type === 'gex_ladder'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
              />
              <DashboardHeatMapWidget
                v-else-if="widget.widget_type === 'heat_map'"
                :config="widget.config"
                @patch-config="patchConfig(widget, $event)"
              />
              <DashboardSeasonalityWidget
                v-else-if="widget.widget_type === 'seasonality'"
                :config="widget.config"
                :override-symbol="effectiveSymbol(widget)"
                @patch-config="patchConfig(widget, $event)"
              />
              <div v-else class="empty-small">Unsupported widget.</div>
            </div>

            <button
              v-if="dashboardStore.editMode"
              class="resize-handle"
              title="Resize"
              @pointerdown.stop="startResize($event, widget)"
            />
          </section>
        </div>
      </div>
    </div>

    <Teleport to="body">
      <div v-if="configWidget" class="config-backdrop" @click.self="handleConfigBackdrop">
        <div class="config-modal">
          <div class="config-header">
            <div>
              <strong>Configure {{ configWidget.title || widgetTitle(configWidget.widget_type) }}</strong>
              <span>{{ widgetTitle(configWidget.widget_type) }}</span>
            </div>
            <button :disabled="configSavePending" @click="closeConfigWidget">x</button>
          </div>

          <div class="config-body" :aria-busy="configSavePending">
            <div v-if="configSaveError" class="dashboard-feedback" role="alert">
              <span>{{ configSaveError }}</span>
              <button type="button" :disabled="configSavePending" @click="retryConfigSave">
                {{ configSavePending ? 'Saving…' : 'Retry save' }}
              </button>
              <button type="button" :disabled="configSavePending" @click="cancelConfigSave">Cancel</button>
            </div>
            <label class="config-field">
              <span>Title</span>
              <input
                :value="configWidget.title || ''"
                placeholder="Widget title"
                @change="patchWidget(configWidget, { title: inputValue($event) || null })"
              />
            </label>

            <label v-if="LINKABLE_TYPES.includes(configWidget.widget_type)" class="config-field">
              <span>Tab link group</span>
              <small class="config-help">Links are scoped to this dashboard tab. Widgets in the same group follow the same selected instrument.</small>
              <div class="link-group-picker">
                <button
                  type="button"
                  class="link-unlinked-btn"
                  :class="{ active: !configWidget.config.linkGroup }"
                  @click="patchConfig(configWidget, { linkGroup: null })"
                >
                  Unlinked
                </button>
                <button
                  v-for="group in activeLinkGroups"
                  :key="group.id"
                  type="button"
                  class="link-group-btn"
                  :class="{ active: configWidget.config.linkGroup === group.id }"
                  :title="`${group.label}${group.symbol ? `: ${group.symbol}` : ''}`"
                  @click="patchConfig(configWidget, { linkGroup: group.id })"
                >
                  <span class="link-swatch" :style="{ background: group.color }" />
                  <span>{{ group.label }}</span>
                  <small v-if="group.symbol">{{ group.symbol }}</small>
                </button>
                <button
                  v-if="canCreateLinkGroupFromCurrent(configWidget)"
                  type="button"
                  class="link-new-btn"
                  @click="createLinkGroup(configWidget)"
                >
                  + New from current
                </button>
              </div>
            </label>

            <label
              v-if="['quote', 'simple_chart', 'advanced_chart', 'instrument_details', 'economic_calendar', 'ratio_chart', 'seasonality', 'options_chain', 'gex_ladder'].includes(configWidget.widget_type)"
              class="config-field"
            >
              <span>Instrument or expression</span>
              <div v-if="isWidgetLinked(configWidget)" class="linked-instrument-summary">
                <span class="link-swatch" :style="{ background: linkGroupColor(configWidget.config.linkGroup) }" />
                <strong>{{ linkedInstrumentText(configWidget) }}</strong>
                <small>Controlled by {{ dashboardLinkGroupLabel(configWidget.config.linkGroup) }} in this tab. Unlink the widget to edit its own instrument.</small>
              </div>
              <DashboardInstrumentSearch
                v-else
                :key="`instrument-${configWidget.id}-${instrumentSearchRevision}`"
                :model-value="configWidget.config.symbol || configWidget.config.expression || ''"
                @select="commitInstrumentSymbol(configWidget, $event)"
              />
            </label>

            <template v-if="configWidget.widget_type === 'comparison_chart'">
              <div class="config-field">
                <span>Compared instruments</span>
                <div
                  v-for="(target, index) in comparisonTargets(configWidget)"
                  :key="index"
                  class="comparison-config-row"
                >
                  <DashboardInstrumentSearch
                    :key="`comparison-${index}-${instrumentSearchRevision}`"
                    :model-value="target.symbol"
                    @select="commitComparisonSymbol(configWidget, index, $event)"
                  />
                  <input
                    type="color"
                    :value="target.color"
                    @input="patchComparisonTarget(configWidget, index, { color: inputValue($event) })"
                  />
                  <button @click="removeComparisonTarget(configWidget, index)">Remove</button>
                </div>
                <button class="config-add" @click="addComparisonTarget(configWidget)">+ Add comparison</button>
              </div>
            </template>

            <label v-if="chartWidgetTypes.includes(configWidget.widget_type)" class="config-field">
              <span>Timeframe</span>
              <select
                :value="configWidget.config.timeframe || 'D1'"
                @change="patchConfig(configWidget, { timeframe: inputValue($event) })"
              >
                <option v-for="tf in timeframes" :key="tf" :value="tf">{{ tf }}</option>
              </select>
            </label>

            <label v-if="lineChartWidgetTypes.includes(configWidget.widget_type)" class="config-field">
              <span>Visible history</span>
              <select
                :value="configWidget.config.barLimit || 300"
                @change="patchConfig(configWidget, { barLimit: Number(inputValue($event)) })"
              >
                <option v-for="option in chartHistoryOptions" :key="option.value" :value="option.value">
                  {{ option.label }}
                </option>
              </select>
            </label>

            <label v-if="configWidget.widget_type === 'advanced_chart'" class="config-field">
              <span>Chart style</span>
              <select
                :value="configWidget.config.chartType || 'candles'"
                @change="patchConfig(configWidget, { chartType: inputValue($event) })"
              >
                <option v-for="bt in CHART_BAR_TYPES" :key="bt.value" :value="bt.value">{{ bt.label }}</option>
              </select>
            </label>

            <template v-if="configWidget.widget_type === 'advanced_chart'">
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showIndicators !== false"
                  @change="patchConfig(configWidget, { showIndicators: checkboxValue($event) })"
                />
                <span>Show instrument indicators</span>
              </label>
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showDrawings !== false"
                  @change="patchConfig(configWidget, { showDrawings: checkboxValue($event) })"
                />
                <span>Show instrument drawings</span>
              </label>
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showAlerts !== false"
                  @change="patchConfig(configWidget, { showAlerts: checkboxValue($event) })"
                />
                <span>Show price alert levels</span>
              </label>
            </template>

            <label v-if="['simple_chart', 'comparison_chart'].includes(configWidget.widget_type)" class="config-check">
              <input
                type="checkbox"
                :checked="configWidget.widget_type === 'comparison_chart' ? configWidget.config.normalize !== false : configWidget.config.normalize === true"
                @change="patchConfig(configWidget, { normalize: checkboxValue($event) })"
              />
              <span>Show performance from first visible bar</span>
            </label>

            <template v-if="configWidget.widget_type === 'watchlist'">
              <label class="config-field">
                <span>Watchlist</span>
                <select
                  :value="configWidget.config.watchlistId || ''"
                  @change="patchConfig(configWidget, { watchlistId: Number(inputValue($event)) || null })"
                >
                  <option value="">First watchlist</option>
                  <option v-for="wl in watchlistStore.watchlists" :key="wl.id" :value="wl.id">{{ wl.name }}</option>
                </select>
              </label>
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showSparklines !== false"
                  @change="patchConfig(configWidget, { showSparklines: checkboxValue($event) })"
                />
                <span>Show line charts for rows</span>
              </label>
            </template>

            <label v-if="configWidget.widget_type === 'screener'" class="config-field">
              <span>Screener</span>
              <select
                :value="configWidget.config.screenerId || ''"
                @change="patchConfig(configWidget, { screenerId: Number(inputValue($event)) || null })"
              >
                <option value="">First screener</option>
                <option v-for="s in screeners" :key="s.id" :value="s.id">{{ s.name }}</option>
              </select>
            </label>

            <template v-if="configWidget.widget_type === 'radar'">
              <label class="config-field">
                <span>Timeframe</span>
                <select
                  :value="configWidget.config.timeframe || 'D1'"
                  @change="patchConfig(configWidget, { timeframe: inputValue($event) })"
                >
                  <option v-for="tf in timeframes" :key="tf" :value="tf">{{ tf }}</option>
                </select>
              </label>
              <label class="config-field">
                <span>Setup types</span>
                <small class="config-help">Leave empty to include every supported radar setup.</small>
                <div class="multi-select-field">
                  <button
                    type="button"
                    class="multi-select-trigger"
                    @click="radarSetupMenuOpen = !radarSetupMenuOpen"
                  >
                    <span>{{ radarSetupSummary(configWidget) }}</span>
                    <span class="multi-select-caret">{{ radarSetupMenuOpen ? '▴' : '▾' }}</span>
                  </button>
                  <div v-if="radarSetupMenuOpen" class="multi-select-menu">
                    <label
                      v-for="type in radarSetupOptions"
                      :key="type.value"
                      class="multi-select-option"
                    >
                      <input
                        type="checkbox"
                        :checked="selectedRadarSetupTypes(configWidget).includes(type.value)"
                        @change="toggleRadarSetupType(configWidget, type.value, checkboxValue($event))"
                      />
                      <span>{{ type.label }}</span>
                    </label>
                    <button
                      v-if="selectedRadarSetupTypes(configWidget).length"
                      type="button"
                      class="multi-select-clear"
                      @click="patchConfig(configWidget, { setup_types: [], setup_type: null })"
                    >
                      Clear selection
                    </button>
                  </div>
                </div>
              </label>
              <label class="config-field">
                <span>State</span>
                <select
                  :value="configWidget.config.state || 'confirmed'"
                  @change="patchConfig(configWidget, { state: inputValue($event) || null })"
                >
                  <option value="confirmed">Confirmed</option>
                  <option value="developing">Developing</option>
                  <option value="resolved">Resolved</option>
                  <option value="invalidated">Invalidated</option>
                  <option value="stale">Stale</option>
                </select>
              </label>
              <label class="config-field">
                <span>Minimum score</span>
                <input
                  type="number"
                  min="0"
                  max="1"
                  step="0.05"
                  :value="configWidget.config.min_score ?? 0.6"
                  @input="patchConfig(configWidget, { min_score: Number(inputValue($event)) || 0 })"
                />
              </label>
              <label class="config-field">
                <span>Row limit</span>
                <input
                  type="number"
                  min="1"
                  max="20"
                  step="1"
                  :value="configWidget.config.limit ?? 6"
                  @input="patchConfig(configWidget, { limit: Number(inputValue($event)) || 6 })"
                />
              </label>
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="(configWidget.config.active_only ?? configWidget.config.fresh_only) !== false"
                  @change="patchConfig(configWidget, { active_only: checkboxValue($event) })"
                />
                <span>Open only</span>
              </label>
            </template>

            <template v-if="configWidget.widget_type === 'heat_map'">
              <label class="config-field">
                <span>Universe</span>
                <select
                  :value="configWidget.config.universeType || 'watchlist'"
                  @change="patchConfig(configWidget, { universeType: inputValue($event) })"
                >
                  <option value="watchlist">Watchlist</option>
                  <option value="screener">Screener</option>
                </select>
              </label>

              <label v-if="(configWidget.config.universeType || 'watchlist') === 'watchlist'" class="config-field">
                <span>Watchlist</span>
                <select
                  :value="configWidget.config.watchlistId || ''"
                  @change="patchConfig(configWidget, { watchlistId: Number(inputValue($event)) || null })"
                >
                  <option value="">First watchlist</option>
                  <option v-for="wl in watchlistStore.watchlists" :key="wl.id" :value="wl.id">{{ wl.name }}</option>
                </select>
              </label>

              <label v-if="configWidget.config.universeType === 'screener'" class="config-field">
                <span>Screener</span>
                <select
                  :value="configWidget.config.screenerId || ''"
                  @change="patchConfig(configWidget, { screenerId: Number(inputValue($event)) || null })"
                >
                  <option value="">First screener</option>
                  <option v-for="s in screeners" :key="s.id" :value="s.id">{{ s.name }}</option>
                </select>
              </label>

              <label class="config-field">
                <span>Sparkline timeframe</span>
                <select
                  :value="configWidget.config.timeframe || 'D1'"
                  @change="patchConfig(configWidget, { timeframe: inputValue($event) })"
                >
                  <option v-for="tf in timeframes" :key="tf" :value="tf">{{ tf }}</option>
                </select>
              </label>

              <label class="config-field">
                <span>Color by</span>
                <select
                  :value="configWidget.config.colorMetric || 'perf_1d'"
                  @change="patchConfig(configWidget, { colorMetric: inputValue($event) })"
                >
                  <option value="perf_1d">1D Performance</option>
                  <option value="perf_1w">1W Performance</option>
                  <option value="perf_1m">1M Performance</option>
                  <option value="perf_mtd">MTD Performance</option>
                  <option value="perf_ytd">YTD Performance</option>
                  <option value="perf_1y">1Y Performance</option>
                  <option value="rsi_14">RSI (14)</option>
                  <option value="rel_volume">Relative Volume</option>
                  <option value="dist_52w_high">Distance to 52w High</option>
                  <option value="dist_52w_low">Distance to 52w Low</option>
                </select>
              </label>

              <label class="config-field">
                <span>Size by</span>
                <select
                  :value="configWidget.config.sizeMetric || 'market_cap'"
                  @change="patchConfig(configWidget, { sizeMetric: inputValue($event) })"
                >
                  <option value="market_cap">Market Cap</option>
                  <option value="avg_volume_30d">Avg Volume (30d)</option>
                  <option value="equal">Equal Weight</option>
                </select>
              </label>

              <label class="config-field">
                <span>Group by</span>
                <select
                  :value="configWidget.config.groupBy || 'sector'"
                  @change="patchConfig(configWidget, { groupBy: inputValue($event) })"
                >
                  <option value="sector">Sector</option>
                  <option value="industry">Industry</option>
                  <option value="none">None (flat)</option>
                </select>
              </label>

              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showAlertBadges !== false"
                  @change="patchConfig(configWidget, { showAlertBadges: checkboxValue($event) })"
                />
                <span>Show alert badges</span>
              </label>
              <label class="config-check">
                <input
                  type="checkbox"
                  :checked="configWidget.config.showSparklines === true"
                  @change="patchConfig(configWidget, { showSparklines: checkboxValue($event) })"
                />
                <span>Show tile sparklines</span>
              </label>
            </template>

            <label v-if="['notes', 'checklist'].includes(configWidget.widget_type)" class="config-field">
              <span>Mode</span>
              <select
                :value="configWidget.config.mode || (configWidget.widget_type === 'checklist' ? 'checklist' : 'notes')"
                @change="patchConfig(configWidget, { mode: inputValue($event) })"
              >
                <option value="notes">Notes</option>
                <option value="checklist">Checklist</option>
              </select>
            </label>

            <label class="config-field">
              <span>Font size</span>
              <select
                :value="configWidget.config.fontSize || 'default'"
                @change="patchConfig(configWidget, { fontSize: inputValue($event) === 'default' ? null : inputValue($event) })"
              >
                <option value="default">Default</option>
                <option value="10">10px (very compact)</option>
                <option value="11">11px (compact)</option>
                <option value="12">12px (small)</option>
                <option value="13">13px (medium)</option>
                <option value="14">14px (large)</option>
                <option value="16">16px (x-large)</option>
              </select>
            </label>
          </div>
        </div>
      </div>
    </Teleport>

    <Teleport to="body">
      <div
        v-if="quickLinkWidget && dashboardStore.editMode"
        class="quick-link-menu"
        :style="{ left: quickLinkMenuPos.x + 'px', top: quickLinkMenuPos.y + 'px' }"
        @click.stop
        @pointerdown.stop
      >
        <div class="quick-link-title">Link group</div>
        <button
          type="button"
          class="quick-link-item"
          :class="{ active: !quickLinkWidget.config.linkGroup }"
          @click="selectQuickLinkGroup(quickLinkWidget, null)"
        >
          <span class="quick-link-none" />
          <span>Unlinked</span>
        </button>
        <button
          v-for="group in activeLinkGroups"
          :key="group.id"
          type="button"
          class="quick-link-item"
          :class="{ active: quickLinkWidget.config.linkGroup === group.id }"
          @click="selectQuickLinkGroup(quickLinkWidget, group.id)"
        >
          <span class="link-swatch" :style="{ background: group.color }" />
          <span>{{ group.label }}</span>
          <small v-if="group.symbol">{{ group.symbol }}</small>
        </button>
        <button
          v-if="canCreateLinkGroupFromCurrent(quickLinkWidget)"
          type="button"
          class="quick-link-item quick-link-new"
          @click="selectQuickNewGroup(quickLinkWidget)"
        >
          + New from current
        </button>
      </div>
    </Teleport>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import DashboardAlertsWidget from '@/components/dashboard/DashboardAlertsWidget.vue'
import DashboardAdvancedChartWidget from '@/components/dashboard/DashboardAdvancedChartWidget.vue'
import DashboardEconomicCalendarWidget from '@/components/dashboard/DashboardEconomicCalendarWidget.vue'
import DashboardHeatMapWidget from '@/components/dashboard/DashboardHeatMapWidget.vue'
import DashboardInstrumentSearch from '@/components/dashboard/DashboardInstrumentSearch.vue'
import DashboardInstrumentDetailsWidget from '@/components/dashboard/DashboardInstrumentDetailsWidget.vue'
import DashboardLineChartWidget from '@/components/dashboard/DashboardLineChartWidget.vue'
import DashboardNotesWidget from '@/components/dashboard/DashboardNotesWidget.vue'
import DashboardOptionsChainWidget from '@/components/dashboard/DashboardOptionsChainWidget.vue'
import DashboardGexWidget from '@/components/dashboard/DashboardGexWidget.vue'
import DashboardQuoteWidget from '@/components/dashboard/DashboardQuoteWidget.vue'
import DashboardRadarWidget from '@/components/dashboard/DashboardRadarWidget.vue'
import DashboardScreenerWidget from '@/components/dashboard/DashboardScreenerWidget.vue'
import DashboardSeasonalityWidget from '@/components/dashboard/DashboardSeasonalityWidget.vue'
import DashboardWatchlistWidget from '@/components/dashboard/DashboardWatchlistWidget.vue'
import { api } from '@/lib/api'
import { useAlertsStore } from '@/stores/alerts'
import { useDashboardStore } from '@/stores/dashboard'
import {
  dashboardLinkGroupColor,
  dashboardLinkGroupLabel,
  useDashboardLinksStore,
} from '@/stores/dashboardLinks'
import { useScreenerAlertsStore } from '@/stores/screener_alerts'
import { useWatchlistStore } from '@/stores/watchlist'
import { CHART_BAR_TYPES } from '@/types'
import type {
  DashboardTab,
  DashboardWidget,
  DashboardWidgetLayout,
  DashboardWidgetType,
  Timeframe,
} from '@/types'

const COL = 56
const ROW = 34
const GAP = 6
const MIN_W = 4
const MIN_H = 4

interface ScreenerOut {
  id: number
  name: string
  timeframe: string
}

const dashboardStore = useDashboardStore()
const watchlistStore = useWatchlistStore()
const alertsStore = useAlertsStore()
const screenerAlertsStore = useScreenerAlertsStore()
const linksStore = useDashboardLinksStore()
const screeners = ref<ScreenerOut[]>([])
const renamingTabId = ref<number | null>(null)
const tabRenameDraft = ref('')
const configWidget = ref<DashboardWidget | null>(null)
const configSaveError = ref('')
const configSavePending = ref(false)
const pendingConfigSave = ref<{ widget: DashboardWidget; config: Record<string, any> } | null>(null)
const instrumentSearchRevision = ref(0)
const layoutSaveError = ref('')
const pendingLayoutSave = ref<{ widget: DashboardWidget; layout: DashboardWidgetLayout } | null>(null)
const radarSetupMenuOpen = ref(false)
const quickLinkWidgetId = ref<number | null>(null)
const quickLinkMenuPos = ref({ x: 0, y: 0 })

const timeframes: Timeframe[] = ['M1', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1', 'W1', 'MN']
const chartWidgetTypes = ['simple_chart', 'advanced_chart', 'comparison_chart', 'ratio_chart']
const lineChartWidgetTypes = ['simple_chart', 'comparison_chart', 'ratio_chart']
const chartHistoryOptions = [
  { value: 100, label: 'Last 100 bars' },
  { value: 300, label: 'Last 300 bars' },
  { value: 500, label: 'Last 500 bars' },
  { value: 1000, label: 'Last 1,000 bars' },
  { value: 2000, label: 'Last 2,000 bars' },
]

const widgetCatalog: Array<{
  type: DashboardWidgetType
  title: string
  description: string
}> = [
  { type: 'quote', title: 'Quote Card', description: 'Last price and daily change' },
  { type: 'simple_chart', title: 'Simple Chart', description: 'Line chart with axes' },
  { type: 'advanced_chart', title: 'Advanced Chart', description: 'Full chart engine' },
  { type: 'comparison_chart', title: 'Comparison Chart', description: 'Normalize several symbols' },
  { type: 'watchlist', title: 'Watchlist', description: 'Saved symbols' },
  { type: 'alerts', title: 'Alerts', description: 'Price and indicator alerts' },
  { type: 'screener', title: 'Screener Results', description: 'Latest run output' },
  { type: 'radar', title: 'Radar', description: 'Top technical radar detections' },
  { type: 'economic_calendar', title: 'Economic Calendar', description: 'Earnings, dividends, splits' },
  { type: 'options_chain', title: 'Options Chain', description: 'Calls, puts, IV, OI, greeks' },
  { type: 'gex_ladder', title: 'GEX / DEX Ladder', description: 'Gamma & delta exposure, key levels' },
  { type: 'heat_map', title: 'Heat Map', description: 'Treemap — perf, RSI, volume, 52w range' },
  { type: 'seasonality', title: 'Seasonality', description: 'Monthly performance patterns' },
  { type: 'instrument_details', title: 'Instrument Details', description: 'Metadata and stats' },
  { type: 'notes', title: 'Notes', description: 'Freeform text' },
  { type: 'checklist', title: 'Checklist', description: 'Reusable task list' },
]

const widgets = computed(() =>
  [...(dashboardStore.activeTab?.widgets ?? [])].sort((a, b) => a.position - b.position || a.id - b.id)
)

watch(() => configWidget.value?.id ?? null, () => {
  radarSetupMenuOpen.value = false
})

const quickLinkWidget = computed(() =>
  widgets.value.find(widget => widget.id === quickLinkWidgetId.value) ?? null
)

const canvasStyle = computed(() => {
  const bounds = widgets.value.reduce(
    (acc, widget) => {
      const layout = normalizedLayout(widget.layout)
      acc.w = Math.max(acc.w, layout.x + layout.w)
      acc.h = Math.max(acc.h, layout.y + layout.h)
      return acc
    },
    { w: 0, h: 0 },
  )
  return {
    width: bounds.w > 0 ? `${bounds.w * (COL + GAP) + GAP}px` : '100%',
    height: bounds.h > 0 ? `${bounds.h * (ROW + GAP) + GAP}px` : '100%',
  }
})

let activeDrag:
  | {
      mode: 'move' | 'resize'
      widget: DashboardWidget
      startX: number
      startY: number
      startLayout: DashboardWidgetLayout
    }
  | null = null
let configSaveGeneration = 0

function openConfigWidget(widget: DashboardWidget) {
  configSaveGeneration++
  configSaveError.value = ''
  configSavePending.value = false
  pendingConfigSave.value = null
  configWidget.value = widget
}

function closeConfigWidget() {
  if (configSavePending.value) return
  configSaveGeneration++
  configSaveError.value = ''
  configSavePending.value = false
  pendingConfigSave.value = null
  configWidget.value = null
}

function handleConfigBackdrop() {
  if (!configSavePending.value) closeConfigWidget()
}

async function reload() {
  try {
    await dashboardStore.loadDefaultDashboard()
  } catch {
    return
  }
  await Promise.allSettled([
    watchlistStore.loadWatchlists(),
    alertsStore.loadAlerts(),
    screenerAlertsStore.loadAlerts(),
    loadScreeners(),
  ])
}

function toggleEdit() {
  dashboardStore.setEditMode(!dashboardStore.editMode)
  quickLinkWidgetId.value = null
}

async function loadScreeners() {
  try {
    screeners.value = await api.get<ScreenerOut[]>('/screeners')
  } catch {
    screeners.value = []
  }
}

function widgetTitle(type: string) {
  return widgetCatalog.find(item => item.type === type)?.title ?? type
}

function finiteNumber(value: unknown, fallback: number) {
  const n = Number(value)
  return Number.isFinite(n) ? n : fallback
}

function normalizedLayout(layout: Partial<DashboardWidgetLayout> = {}) {
  return {
    x: Math.max(0, Math.round(finiteNumber(layout.x, 0))),
    y: Math.max(0, Math.round(finiteNumber(layout.y, 0))),
    w: Math.max(MIN_W, Math.round(finiteNumber(layout.w, MIN_W))),
    h: Math.max(MIN_H, Math.round(finiteNumber(layout.h, MIN_H))),
  }
}

function widgetStyle(widget: DashboardWidget) {
  const layout = normalizedLayout(widget.layout)
  return {
    left: `${layout.x * (COL + GAP) + GAP}px`,
    top: `${layout.y * (ROW + GAP) + GAP}px`,
    width: `${layout.w * COL + (layout.w - 1) * GAP}px`,
    height: `${layout.h * ROW + (layout.h - 1) * GAP}px`,
  }
}

function inputValue(event: Event) {
  return (event.target as HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement).value
}

function startTabRename(tab: DashboardTab) {
  if (!dashboardStore.editMode) return
  renamingTabId.value = tab.id
  tabRenameDraft.value = tab.name
  nextTick(() => document.querySelector<HTMLInputElement>('.tab-input')?.select())
}

async function commitTabRename(tab: DashboardTab) {
  if (renamingTabId.value !== tab.id) return
  const name = tabRenameDraft.value.trim()
  renamingTabId.value = null
  if (name && name !== tab.name) await dashboardStore.renameTab(tab.id, name)
}

async function addWidget(type: DashboardWidgetType) {
  const spot = nextWidgetSpot()
  const widget = await dashboardStore.addWidget({
    widget_type: type,
    title: null,
    layout: defaultLayout(type, spot),
    config: defaultConfig(type),
    style: {},
  })
  if (widget) configWidget.value = widget
}

function nextWidgetSpot() {
  const maxBottom = widgets.value.reduce((max, widget) => {
    const layout = normalizedLayout(widget.layout)
    return Math.max(max, layout.y + layout.h)
  }, 0)
  return { x: 0, y: maxBottom }
}

function defaultLayout(type: DashboardWidgetType, spot: { x: number; y: number }) {
  const sizes: Record<string, { w: number; h: number }> = {
    quote: { w: 6, h: 6 },
    simple_chart: { w: 10, h: 8 },
    advanced_chart: { w: 16, h: 12 },
    comparison_chart: { w: 12, h: 8 },
    ratio_chart: { w: 10, h: 8 },
    watchlist: { w: 9, h: 10 },
    alerts: { w: 8, h: 8 },
    screener: { w: 10, h: 8 },
    radar: { w: 10, h: 9 },
    economic_calendar: { w: 10, h: 8 },
    options_chain: { w: 16, h: 10 },
    heat_map: { w: 16, h: 14 },
    seasonality: { w: 12, h: 10 },
    instrument_details: { w: 8, h: 8 },
    notes: { w: 8, h: 6 },
    checklist: { w: 8, h: 7 },
  }
  return { x: spot.x, y: spot.y, ...(sizes[type] ?? { w: 8, h: 6 }) }
}

function defaultConfig(type: DashboardWidgetType) {
  if (type === 'comparison_chart') {
    return {
      targets: [
        { symbol: 'SPY', label: 'SPY', color: '#64b5f6' },
        { symbol: 'QQQ', label: 'QQQ', color: '#81c784' },
        { symbol: 'DIA', label: 'DIA', color: '#ffb74d' },
      ],
      timeframe: 'D1',
      barLimit: 300,
      normalize: true,
    }
  }
  if (type === 'ratio_chart') return { expression: '=SPY/GLD', timeframe: 'D1', barLimit: 300 }
  if (type === 'watchlist') return { watchlistId: null, showSparklines: true }
  if (type === 'radar') {
    return {
      timeframe: 'D1',
      setup_type: '',
      setup_types: [],
      state: 'confirmed',
      min_score: 0.6,
      limit: 6,
      active_only: true,
    }
  }
  if (type === 'heat_map') return {
    universeType: 'watchlist',
    watchlistId: null,
    screenerId: null,
    colorMetric: 'perf_1d',
    sizeMetric: 'market_cap',
    groupBy: 'sector',
    timeframe: 'D1',
    showAlertBadges: true,
    showSparklines: false,
  }
  if (type === 'screener') return { screenerId: null }
  if (type === 'economic_calendar') return { symbol: 'SPY' }
  if (type === 'options_chain') return { symbol: 'SPY' }
  if (type === 'seasonality') return { symbol: 'SPY' }
  if (type === 'alerts') return {}
  if (type === 'notes') return { text: '' }
  if (type === 'checklist') {
    return {
      mode: 'checklist',
      items: [
        { id: 'macro', text: 'Review macro calendar', done: false },
        { id: 'alerts', text: 'Check active alerts', done: false },
      ],
    }
  }
  if (type === 'advanced_chart') {
    return {
      symbol: 'SPY',
      timeframe: 'D1',
      chartType: 'candles',
      showIndicators: true,
      showDrawings: true,
      showAlerts: true,
    }
  }
  return { symbol: 'SPY', timeframe: 'D1', chartType: 'line', barLimit: 300 }
}

const radarSetupOptions = [
  { value: 'approaching_support', label: 'Approaching support' },
  { value: 'approaching_resistance', label: 'Approaching resistance' },
  { value: 'compression_support', label: 'Compression support' },
  { value: 'compression_resistance', label: 'Compression resistance' },
  { value: 'breakout', label: 'Breakout' },
  { value: 'breakout_retest', label: 'Breakout retest' },
  { value: 'breakdown', label: 'Breakdown' },
  { value: 'breakdown_retest', label: 'Breakdown retest' },
  { value: 'fakeout', label: 'Fakeout' },
  { value: 'fakedown', label: 'Fakedown' },
  { value: 'failed_reclaim', label: 'Failed reclaim' },
  { value: 'failed_breakdown_recovery', label: 'Failed breakdown recovery' },
  { value: 'reclaim', label: 'Reclaim' },
  { value: 'rejection', label: 'Rejection' },
]

function selectedRadarSetupTypes(widget: DashboardWidget) {
  const values = Array.isArray(widget.config.setup_types)
    ? widget.config.setup_types.map((value: unknown) => String(value || '').trim()).filter(Boolean)
    : []
  if (values.length) return values
  const single = String(widget.config.setup_type || '').trim()
  return single ? [single] : []
}

function radarSetupSummary(widget: DashboardWidget) {
  const values = selectedRadarSetupTypes(widget)
  if (!values.length) return 'All setups'
  if (values.length === 1) {
    return radarSetupOptions.find(option => option.value === values[0])?.label ?? values[0]
  }
  return `${values.length} setups selected`
}

function updateRadarSetupTypes(widget: DashboardWidget, values: string[]) {
  patchConfig(widget, {
    setup_types: values,
    setup_type: values.length === 1 ? values[0] : null,
  })
}

function toggleRadarSetupType(widget: DashboardWidget, value: string, checked: boolean) {
  const next = new Set(selectedRadarSetupTypes(widget))
  if (checked) next.add(value)
  else next.delete(value)
  updateRadarSetupTypes(widget, [...next])
}

async function duplicateWidget(widget: DashboardWidget) {
  const layout = normalizedLayout(widget.layout)
  await dashboardStore.addWidget({
    widget_type: widget.widget_type as DashboardWidgetType,
    title: widget.title,
    layout: { ...layout, x: layout.x + 1, y: layout.y + 1 },
    config: { ...widget.config },
    style: { ...widget.style },
  })
}

async function patchWidget(widget: DashboardWidget, patch: Partial<DashboardWidget>) {
  await dashboardStore.updateWidget(widget.id, patch)
}

// ── Link group helpers ─────────────────────────────────────────────────────────
const LINKABLE_TYPES = ['quote', 'simple_chart', 'advanced_chart', 'instrument_details', 'economic_calendar', 'seasonality', 'ratio_chart', 'options_chain', 'gex_ladder']

const linkScope = computed(() => dashboardStore.activeTab?.id ?? 'dashboard')
const activeLinkGroups = computed(() => {
  const counts = new Map<string, number>()
  for (const widget of widgets.value) {
    if (!isLinkableWidget(widget)) continue
    const group = normalizedLinkGroup(widget.config.linkGroup)
    if (group) {
      counts.set(group, (counts.get(group) ?? 0) + 1)
    }
  }

  return [...counts.keys()]
    .sort(compareLinkGroups)
    .map(group => ({
      id: group,
      label: dashboardLinkGroupLabel(group),
      color: dashboardLinkGroupColor(group),
      count: counts.get(group) ?? 0,
      symbol: resolvedLinkSymbol(group),
    }))
})

function normalizedLinkGroup(group: unknown): string {
  return typeof group === 'string' ? group.trim() : ''
}

function isLinkableWidget(widget: DashboardWidget): boolean {
  return LINKABLE_TYPES.includes(widget.widget_type)
}

function effectiveSymbol(widget: DashboardWidget): string | undefined {
  if (!isLinkableWidget(widget)) return undefined
  const group = normalizedLinkGroup(widget.config.linkGroup)
  if (!group) return undefined
  return resolvedLinkSymbol(group) || undefined
}

function linkGroupColor(group: string | undefined): string {
  return dashboardLinkGroupColor(group)
}

function linkGroupTitle(widget: DashboardWidget): string {
  const group = normalizedLinkGroup(widget.config.linkGroup)
  const symbol = group ? resolvedLinkSymbol(group) : ''
  return symbol
    ? `${dashboardLinkGroupLabel(group)} in this tab: ${symbol}`
    : `${dashboardLinkGroupLabel(group)} in this tab`
}

function quickLinkTitle(widget: DashboardWidget): string {
  if (!dashboardStore.editMode) return linkGroupTitle(widget)
  const group = normalizedLinkGroup(widget.config.linkGroup)
  return group ? `${linkGroupTitle(widget)}. Click to change.` : 'Unlinked. Click to choose a link group.'
}

function toggleQuickLinkMenu(widget: DashboardWidget, event: MouseEvent) {
  if (!dashboardStore.editMode || !isLinkableWidget(widget)) return
  if (quickLinkWidgetId.value === widget.id) {
    quickLinkWidgetId.value = null
    return
  }
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const menuW = 172
  const menuH = 220
  quickLinkMenuPos.value = {
    x: Math.max(8, Math.min(rect.left - 4, window.innerWidth - menuW - 8)),
    y: Math.max(8, Math.min(rect.bottom + 8, window.innerHeight - menuH - 8)),
  }
  quickLinkWidgetId.value = widget.id
}

async function selectQuickLinkGroup(widget: DashboardWidget, group: string | null) {
  quickLinkWidgetId.value = null
  await patchConfig(widget, { linkGroup: group })
}

async function selectQuickNewGroup(widget: DashboardWidget) {
  quickLinkWidgetId.value = null
  await createLinkGroup(widget)
}

function isWidgetLinked(widget: DashboardWidget): boolean {
  return !!normalizedLinkGroup(widget.config.linkGroup)
}

function linkedInstrumentText(widget: DashboardWidget): string {
  const group = normalizedLinkGroup(widget.config.linkGroup)
  if (!group) return 'Unlinked'
  return resolvedLinkSymbol(group) || configTargetSymbol(widget) || 'No instrument selected'
}

function resolvedLinkSymbol(group: string): string {
  return linksStore.getGroupSymbol(linkScope.value, group) || firstConfiguredGroupSymbol(group)
}

function firstConfiguredGroupSymbol(group: string): string {
  for (const widget of widgets.value) {
    if (!isLinkableWidget(widget)) continue
    if (normalizedLinkGroup(widget.config.linkGroup) !== group) continue
    const symbol = configTargetSymbol(widget)
    if (symbol) return symbol
  }
  return ''
}

function compareLinkGroups(a: string, b: string): number {
  const ai = linkGroupNumber(a)
  const bi = linkGroupNumber(b)
  if (ai != null && bi != null) return ai - bi
  if (ai != null) return -1
  if (bi != null) return 1
  return a.localeCompare(b)
}

function linkGroupNumber(group: string): number | null {
  const match = group.match(/^group-(\d+)$/)
  return match ? Number(match[1]) : null
}

function nextLinkGroupId() {
  const used = new Set(activeLinkGroups.value.map(group => group.id))
  let index = 1
  while (used.has(`group-${index}`)) index += 1
  return `group-${index}`
}

function groupForInstrumentSymbol(symbol: string, excludedGroup = ''): string | null {
  const normalized = symbol.trim().toUpperCase()
  if (!normalized) return null

  for (const group of activeLinkGroups.value) {
    if (group.id === excludedGroup) continue
    if (group.symbol.trim().toUpperCase() === normalized) return group.id
  }
  return null
}

function canCreateLinkGroupFromCurrent(widget: DashboardWidget | null): boolean {
  if (!widget || normalizedLinkGroup(widget.config.linkGroup)) return false

  const symbol = configTargetSymbol(widget)
  return !!symbol && !groupForInstrumentSymbol(symbol)
}

async function createLinkGroup(widget: DashboardWidget) {
  const symbol = configTargetSymbol(widget)
  if (!symbol) return

  await patchConfig(widget, { linkGroup: groupForInstrumentSymbol(symbol) ?? nextLinkGroupId() })
}

function configTargetSymbol(widget: DashboardWidget, config: Record<string, any> = widget.config): string {
  const raw = config.symbol ?? config.expression ?? ''
  return String(raw).trim().toUpperCase()
}

async function patchConfig(widget: DashboardWidget, patch: Record<string, any>) {
  const nextConfig = { ...widget.config, ...patch }
  if (!isLinkableWidget(widget)) {
    delete nextConfig.linkGroup
  }

  await persistConfig(widget, nextConfig)
}

async function commitInstrumentSymbol(widget: DashboardWidget, symbol: string) {
  try {
    await patchConfig(widget, { symbol })
  } finally {
    instrumentSearchRevision.value += 1
  }
}

async function commitComparisonSymbol(widget: DashboardWidget, index: number, symbol: string) {
  try {
    await patchComparisonTarget(widget, index, { symbol, label: symbol })
  } finally {
    instrumentSearchRevision.value += 1
  }
}

async function persistConfig(widget: DashboardWidget, nextConfig: Record<string, any>) {
  if (configSavePending.value) return
  const generation = ++configSaveGeneration
  const scope = linkScope.value
  configSaveError.value = ''
  configSavePending.value = true
  pendingConfigSave.value = { widget, config: nextConfig }
  try {
    await dashboardStore.updateWidget(widget.id, { config: nextConfig })
    const nextGroup = isLinkableWidget(widget) ? normalizedLinkGroup(nextConfig.linkGroup) : ''
    if (nextGroup) {
      const symbol = configTargetSymbol(widget, nextConfig) || resolvedLinkSymbol(nextGroup)
      if (symbol) linksStore.setGroupSymbol(scope, nextGroup, symbol)
    }
    if (generation === configSaveGeneration) pendingConfigSave.value = null
  } catch {
    if (generation === configSaveGeneration) configSaveError.value = 'Could not save this widget setting. The previous saved value was restored.'
  } finally {
    if (generation === configSaveGeneration) configSavePending.value = false
  }
}

async function retryConfigSave() {
  const pending = pendingConfigSave.value
  if (!pending || configSavePending.value) return
  await persistConfig(pending.widget, pending.config)
}

function cancelConfigSave() {
  if (configSavePending.value) return
  configSaveGeneration++
  configSaveError.value = ''
  pendingConfigSave.value = null
  instrumentSearchRevision.value += 1
}

function dismissLayoutSaveError() {
  layoutSaveError.value = ''
  pendingLayoutSave.value = null
}

async function retryLayoutSave() {
  const pending = pendingLayoutSave.value
  if (!pending) return
  layoutSaveError.value = ''
  try {
    await dashboardStore.saveWidgetLayout(pending.widget.id, pending.layout)
    pendingLayoutSave.value = null
  } catch {
    layoutSaveError.value = 'Layout could not be saved. The previous saved arrangement was restored.'
  }
}

function checkboxValue(event: Event) {
  return (event.target as HTMLInputElement).checked
}

function comparisonTargets(widget: DashboardWidget) {
  if (Array.isArray(widget.config.targets) && widget.config.targets.length) {
    return widget.config.targets.map((target: any, index: number) => ({
      symbol: String(target.symbol ?? ''),
      label: String(target.label ?? target.symbol ?? ''),
      color: String(target.color ?? defaultColor(index)),
    }))
  }
  return String(widget.config.symbols ?? 'SPY,QQQ,DIA')
    .split(',')
    .map((symbol, index) => ({
      symbol: symbol.trim(),
      label: symbol.trim(),
      color: defaultColor(index),
    }))
    .filter(target => target.symbol)
}

function defaultColor(index: number) {
  return ['#64b5f6', '#81c784', '#ffb74d', '#ba68c8', '#f06292', '#4dd0e1'][index % 6]
}

function patchedComparisonConfig(widget: DashboardWidget, index: number, patch: Record<string, any>) {
  const targets = comparisonTargets(widget)
  targets[index] = { ...targets[index], ...patch }
  return { ...widget.config, targets }
}

async function patchComparisonTarget(widget: DashboardWidget, index: number, patch: Record<string, any>) {
  await persistConfig(widget, patchedComparisonConfig(widget, index, patch))
}

async function addComparisonTarget(widget: DashboardWidget) {
  const targets = comparisonTargets(widget)
  targets.push({ symbol: 'IWM', label: 'IWM', color: defaultColor(targets.length) })
  await patchConfig(widget, { targets })
}

async function removeComparisonTarget(widget: DashboardWidget, index: number) {
  const targets = comparisonTargets(widget).filter((_, i) => i !== index)
  await patchConfig(widget, { targets })
}

function startMove(event: PointerEvent, widget: DashboardWidget) {
  if (!dashboardStore.editMode) return
  if ((event.target as HTMLElement).closest('button,input,select,textarea,a')) return
  beginDrag(event, widget, 'move')
}

function startResize(event: PointerEvent, widget: DashboardWidget) {
  beginDrag(event, widget, 'resize')
}

function beginDrag(event: PointerEvent, widget: DashboardWidget, mode: 'move' | 'resize') {
  layoutSaveError.value = ''
  pendingLayoutSave.value = null
  activeDrag = {
    mode,
    widget,
    startX: event.clientX,
    startY: event.clientY,
    startLayout: normalizedLayout(widget.layout),
  }
  ;(event.currentTarget as HTMLElement).setPointerCapture(event.pointerId)
  window.addEventListener('pointermove', onPointerMove)
  window.addEventListener('pointerup', onPointerUp, { once: true })
}

function onPointerMove(event: PointerEvent) {
  if (!activeDrag) return
  const dx = Math.round((event.clientX - activeDrag.startX) / (COL + GAP))
  const dy = Math.round((event.clientY - activeDrag.startY) / (ROW + GAP))
  const next =
    activeDrag.mode === 'move'
      ? {
          ...activeDrag.startLayout,
          x: Math.max(0, activeDrag.startLayout.x + dx),
          y: Math.max(0, activeDrag.startLayout.y + dy),
        }
      : {
          ...activeDrag.startLayout,
          w: Math.max(MIN_W, activeDrag.startLayout.w + dx),
          h: Math.max(MIN_H, activeDrag.startLayout.h + dy),
        }
  activeDrag.widget.layout = next
}

async function onPointerUp() {
  if (!activeDrag) return
  const { widget, startLayout } = activeDrag
  const layout = normalizedLayout(widget.layout)
  activeDrag = null
  window.removeEventListener('pointermove', onPointerMove)
  try {
    await dashboardStore.saveWidgetLayout(widget.id, layout)
    layoutSaveError.value = ''
    pendingLayoutSave.value = null
  } catch {
    widget.layout = startLayout
    pendingLayoutSave.value = { widget, layout }
    layoutSaveError.value = 'Layout could not be saved. The previous saved arrangement was restored.'
  }
}

onMounted(reload)
onUnmounted(() => {
  window.removeEventListener('pointermove', onPointerMove)
})

function onDashboardClick() {
  quickLinkWidgetId.value = null
}
</script>

<style scoped>
.dashboard-view {
  height: 100%;
  display: flex;
  flex-direction: column;
  background: #080808;
  color: #ccc;
  min-width: 0;
}
.dashboard-feedback {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid #7a3838;
  border-radius: 4px;
  background: #241414;
  color: #ffc9c9;
  font-size: 12px;
}
.dashboard-feedback button {
  background: #171717;
  border: 1px solid #663737;
  color: inherit;
  border-radius: 3px;
  padding: 4px 7px;
}
.config-body[aria-busy='true'] { pointer-events: none; opacity: 0.82; }
.dashboard-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 18px 10px;
  border-bottom: 1px solid #181818;
  background: #0b0b0b;
  flex-shrink: 0;
}
.dashboard-header h1 {
  font-size: 18px;
  color: #f2f2f2;
  margin: 0 0 4px;
}
.dashboard-header p {
  color: #666;
  font-size: 11px;
}
.header-actions { display: flex; gap: 8px; align-items: center; }
.dash-btn,
.tab-add,
.catalog-item,
.widget-tools button {
  background: #151515;
  color: #bbb;
  border: 1px solid #282828;
  border-radius: 6px;
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
}
.dash-btn {
  padding: 7px 11px;
}
.dash-btn:hover,
.tab-add:hover,
.catalog-item:hover,
.widget-tools button:hover { border-color: #3a3a3a; background: #1b1b1b; }
.dash-btn.primary.active,
.dash-btn.primary:hover {
  color: #64b5f6;
  border-color: #245177;
  background: #0e1a24;
}
.tab-bar {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 8px 18px;
  border-bottom: 1px solid var(--tc-border);
  background: var(--tc-panel-bg);
  flex-shrink: 0;
  overflow-x: auto;
  flex-wrap: nowrap;
  scrollbar-width: thin;
  scrollbar-color: #333 transparent;
}
.tab-btn {
  flex-shrink: 0;
  height: 28px;
  min-width: 84px;
  padding: 0 12px;
  border: 1px solid #222;
  border-radius: 6px;
  background: #111;
  color: #777;
  cursor: pointer;
  font-family: inherit;
  font-size: 11px;
}
.tab-btn.active {
  color: #eee;
  border-color: #345;
  background: #121a20;
}
.tab-input {
  width: 90px;
  background: #050505;
  color: #eee;
  border: 1px solid #333;
  border-radius: 4px;
  padding: 3px 5px;
  font-family: inherit;
  font-size: 11px;
}
.tab-add {
  padding: 6px 9px;
}
.tab-add.danger,
.widget-tools .danger { color: #ef5350; }
.dashboard-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #555;
  font-size: 13px;
}
.dashboard-state.error { color: #ef5350; }
.dashboard-body {
  flex: 1;
  display: flex;
  min-height: 0;
}
.widget-catalog {
  width: 216px;
  padding: 10px;
  border-right: 1px solid var(--tc-border);
  background: var(--tc-window-bg);
  overflow-y: auto;
  flex-shrink: 0;
}
.catalog-title {
  color: #777;
  font-size: 10px;
  text-transform: uppercase;
  margin: 2px 2px 8px;
}
.catalog-item {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 4px;
  text-align: left;
  padding: 9px;
  margin-bottom: 7px;
}
.catalog-item span { color: #ddd; font-size: 12px; }
.catalog-item small { color: #666; font-size: 10px; line-height: 1.35; }
.dashboard-scroll {
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: auto;
  background-color: #080808;
  background-image:
    linear-gradient(#101010 1px, transparent 1px),
    linear-gradient(90deg, #101010 1px, transparent 1px);
  background-size: 62px 40px;
}
.dashboard-canvas {
  position: relative;
  min-width: 100%;
  min-height: 100%;
}
.canvas-empty {
  position: absolute;
  inset: 0;
  min-height: 360px;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-direction: column;
  gap: 14px;
  color: #666;
  text-align: center;
  font-size: 12px;
}
.canvas-empty strong {
  display: block;
  color: #ddd;
  font-size: 15px;
  margin-bottom: 6px;
}
.canvas-empty span { display: block; }
.dashboard-widget {
  position: absolute;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  border: 1px solid var(--tc-border);
  border-radius: var(--tc-radius);
  background: var(--tc-panel-bg);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.22);
}
.dashboard-widget.editing {
  border-color: #2f4d62;
}
.widget-header {
  height: 30px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 0 9px;
  border-bottom: 1px solid var(--tc-border);
  background: var(--tc-header-bottom);
  flex-shrink: 0;
}
.editing .widget-header { cursor: move; }
.widget-title {
  display: flex;
  align-items: center;
  gap: 4px;
  color: #ddd;
  font-size: 11px;
  font-weight: 700;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.widget-tools {
  display: flex;
  gap: 5px;
  flex-shrink: 0;
}
.widget-tools button {
  padding: 3px 6px;
  font-size: 10px;
}
.widget-body {
  flex: 1;
  min-height: 0;
  padding: 9px;
  overflow: hidden;
}
.list-widget {
  height: 100%;
  min-height: 0;
  overflow: auto;
  display: flex;
  flex-direction: column;
}
.list-row {
  display: grid;
  grid-template-columns: 76px 1fr auto;
  gap: 8px;
  align-items: center;
  min-height: 28px;
  padding: 5px 0;
  border-bottom: 1px solid #181818;
  font-size: 11px;
}
.list-row a {
  color: #64b5f6;
  text-decoration: none;
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
}
.list-row span {
  color: #888;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.list-row b {
  font-size: 9px;
  color: #777;
  font-weight: 500;
}
.list-row b.active { color: #81c784; }
.list-row b.triggered { color: #ffb74d; }
.empty-small {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--tc-text-muted);
  font-size: 12px;
  text-align: center;
}
.resize-handle {
  position: absolute;
  right: 4px;
  bottom: 4px;
  width: 14px;
  height: 14px;
  border: 1px solid #37627e;
  border-radius: 3px;
  background: #0f1f2e;
  cursor: nwse-resize;
}
.config-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1000;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(0, 0, 0, 0.62);
}
.config-modal {
  width: min(680px, calc(100vw - 72px));
  max-height: min(720px, calc(100vh - 72px));
  display: flex;
  flex-direction: column;
  border: 1px solid #2c2c2c;
  border-radius: 6px;
  background: #101010;
  box-shadow: 0 18px 60px rgba(0, 0, 0, 0.55);
}
.config-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-bottom: 1px solid #1f1f1f;
}
.config-header strong {
  display: block;
  color: #eee;
  font-size: 13px;
}
.config-header span {
  display: block;
  color: #666;
  font-size: 10px;
  margin-top: 3px;
}
.config-header button,
.config-add,
.comparison-config-row button {
  background: #151515;
  color: #aaa;
  border: 1px solid #282828;
  border-radius: 4px;
  padding: 5px 8px;
  font-family: inherit;
  font-size: 10px;
  cursor: pointer;
}
.config-body {
  padding: 14px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 13px;
}
.config-field {
  display: grid;
  gap: 6px;
  color: #777;
  font-size: 10px;
}
.config-help {
  color: #666;
  font-size: 10px;
  line-height: 1.35;
}
.config-field > input,
.config-field > select {
  width: 100%;
  background: #050505;
  color: #ccc;
  border: 1px solid #282828;
  border-radius: 4px;
  padding: 7px 8px;
  font-family: inherit;
  font-size: 11px;
}
.multi-select-field {
  position: relative;
}
.multi-select-trigger {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  background: #050505;
  color: #ccc;
  border: 1px solid #282828;
  border-radius: 4px;
  padding: 7px 8px;
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
}
.multi-select-caret {
  color: #777;
  flex-shrink: 0;
}
.multi-select-menu {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  right: 0;
  z-index: 4;
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 248px;
  overflow: auto;
  background: #101010;
  border: 1px solid #2b2b2b;
  border-radius: 6px;
  padding: 8px;
  box-shadow: 0 16px 32px rgba(0, 0, 0, 0.42);
}
.multi-select-option {
  display: flex;
  align-items: center;
  gap: 8px;
  color: #b8b8b8;
  font-size: 11px;
}
.multi-select-option input {
  margin: 0;
}
.multi-select-clear {
  margin-top: 4px;
  align-self: flex-start;
  background: #171717;
  color: #9fbfe4;
  border: 1px solid #2f2f2f;
  border-radius: 4px;
  padding: 5px 7px;
  font-family: inherit;
  font-size: 10px;
  cursor: pointer;
}
.linked-instrument-summary {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 7px;
  align-items: center;
  background: #070707;
  border: 1px solid #242424;
  border-radius: 4px;
  padding: 7px 8px;
  color: #b8b8b8;
}
.linked-instrument-summary strong {
  color: #e0e0e0;
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.linked-instrument-summary small {
  grid-column: 2;
  color: #777;
  line-height: 1.35;
}
.config-check {
  display: flex;
  align-items: center;
  gap: 8px;
  color: #aaa;
  font-size: 11px;
}
.comparison-config-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 42px auto;
  gap: 7px;
  align-items: center;
  margin-bottom: 7px;
}
.comparison-config-row input[type='color'] {
  width: 42px;
  height: 30px;
  padding: 2px;
  background: #050505;
  border: 1px solid #282828;
  border-radius: 4px;
}
.link-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.quick-link-wrap {
  position: relative;
  display: inline-flex;
  align-items: center;
  flex-shrink: 0;
}
.quick-link-dot {
  width: 9px;
  height: 9px;
  padding: 0;
  border: 0;
  cursor: default;
}
.editing .quick-link-dot {
  cursor: pointer;
}
.quick-link-dot.unlinked {
  background: transparent;
  border: 1px solid #4a4a4a;
}
.quick-link-dot:hover {
  box-shadow: 0 0 0 3px rgba(100, 181, 246, 0.12);
}
.quick-link-menu {
  position: fixed;
  z-index: 9999;
  min-width: 172px;
  border: 1px solid #2a2a2a;
  border-radius: 6px;
  background: #101010;
  box-shadow: 0 12px 36px rgba(0,0,0,0.55);
  padding: 6px;
}
.quick-link-title {
  color: #666;
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  padding: 3px 5px 6px;
}
.quick-link-item {
  width: 100%;
  min-height: 25px;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 6px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: #aaa;
  font-family: inherit;
  font-size: 10px;
  text-align: left;
  cursor: pointer;
  padding: 4px 5px;
}
.quick-link-item:hover,
.quick-link-item.active {
  background: #1b1b1b;
  color: #eee;
}
.quick-link-item small {
  color: #777;
  max-width: 56px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.quick-link-none {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  border: 1px solid #555;
}
.quick-link-new {
  display: block;
  color: #8bbfe8;
  border-top: 1px solid #202020;
  margin-top: 4px;
  padding-top: 7px;
}
.link-group-picker {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
  padding: 4px 0;
}
.link-group-btn,
.link-unlinked-btn,
.link-new-btn {
  min-height: 26px;
  border-radius: 4px;
  border: 1px solid #282828;
  background: #151515;
  color: #aaa;
  font-family: inherit;
  font-size: 10px;
  cursor: pointer;
}
.link-group-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 7px;
}
.link-group-btn small {
  color: #777;
  max-width: 64px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.link-swatch {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
}
.link-unlinked-btn,
.link-new-btn {
  padding: 4px 8px;
}
.link-group-btn.active,
.link-unlinked-btn.active {
  color: #f0f0f0;
  border-color: #64b5f6;
  background: #101a22;
}
.link-group-btn:hover,
.link-unlinked-btn:hover,
.link-new-btn:hover {
  border-color: #3a3a3a;
  background: #1b1b1b;
}

/* Route-specific shell surfaces; widget data colors remain semantic. */
.dashboard-view { background: var(--tc-window-bg); color: var(--tc-text); font-family: var(--tc-font-family); }
.dashboard-header { padding: 10px 12px; border-color: var(--tc-border); background: var(--tc-header-bottom); }
.dashboard-header h1 { color: var(--tc-text); font-size: 17px; }
.dashboard-header p, .catalog-title, .dashboard-state { color: var(--tc-text-muted); }
.tab-bar { gap: 0; padding: 0 8px; border-color: var(--tc-border); background: var(--tc-panel-bg); }
.tab-btn { height: var(--tc-tab-height); border-radius: var(--tc-radius); border-color: var(--tc-border); background: var(--tc-panel-bg); color: var(--tc-text-muted); }
.tab-btn.active { border-color: var(--tc-accent); background: color-mix(in srgb, var(--tc-accent) 13%, var(--tc-control-bg)); color: var(--tc-accent-soft); }
.tab-input { border-radius: var(--tc-radius); border-color: var(--tc-border-strong); background: var(--tc-input-bg); color: var(--tc-text); }
.widget-catalog { border-color: var(--tc-border); background: var(--tc-window-bg); }
.catalog-item, .dash-btn, .tab-add, .widget-tools button,
.link-group-btn, .link-unlinked-btn, .link-new-btn {
  border-color: var(--tc-border-strong);
  border-radius: var(--tc-radius);
  background: var(--tc-control-bg);
  color: var(--tc-text);
}
.catalog-item:hover, .dash-btn:hover, .tab-add:hover,
.widget-tools button:hover, .link-group-btn:hover,
.link-unlinked-btn:hover, .link-new-btn:hover { border-color: var(--tc-accent); }
.dash-btn.primary.active, .dash-btn.primary:hover,
.link-group-btn.active, .link-unlinked-btn.active {
  border-color: var(--tc-accent);
  background: color-mix(in srgb, var(--tc-accent) 13%, var(--tc-control-bg));
  color: var(--tc-accent-soft);
}
.dashboard-view :is(button, input, select, textarea, a):focus-visible { outline: 2px solid var(--tc-accent); outline-offset: 2px; }
.dashboard-view :is(input, select, textarea) { border-radius: var(--tc-radius); }
.config-modal .config-field,
.config-modal .config-help { color: var(--tc-text-muted); }
.config-modal .config-field > :is(input, select, textarea) {
  border-color: var(--tc-border-strong);
  border-radius: var(--tc-radius);
  background-color: var(--tc-input-bg);
  color: var(--tc-text);
  font-family: var(--tc-font-family);
}
</style>

<style>
/* Override descendant font sizes only when an explicit font size is configured */
[data-fsize] * {
  font-size: var(--wfs) !important;
}
</style>
