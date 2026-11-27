import { init, use } from 'echarts/core';
import { BarChart, LineChart, PieChart, ScatterChart } from 'echarts/charts';
import { GridComponent, TooltipComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { displayNumber } from './chart-model.js';

use([BarChart, LineChart, PieChart, ScatterChart, GridComponent, TooltipComponent, CanvasRenderer]);

export function mountChart(element, model, locale) {
  const theme = getComputedStyle(element);
  const ink = theme.getPropertyValue('--ink').trim();
  const muted = theme.getPropertyValue('--muted').trim();
  const rule = theme.getPropertyValue('--rule').trim();
  const green = theme.getPropertyValue('--chart').trim();
  const paper = theme.getPropertyValue('--paper').trim();
  const format = (value, ratio, compact = false) => value === null || value === undefined
    ? '—'
    : displayNumber(value, locale, { ratio, compact });
  const chart = init(element, null, { renderer: 'canvas' });
  const isScatter = model.type === 'scatter';
  const tooltip = {
    renderMode: 'richText',
    trigger: isScatter || model.type === 'pie' ? 'item' : 'axis',
    textStyle: { color: ink },
    backgroundColor: paper,
    borderColor: rule,
    confine: true,
    valueFormatter: (value) => Array.isArray(value)
      ? value.map((coordinate, index) => format(coordinate, index === 1 && model.ratio))
      : format(value, model.ratio),
  };
  const base = { animation: false, textStyle: { color: ink }, color: [green], tooltip };
  if (model.type === 'pie') {
    chart.setOption({
      ...base,
      color: [green, '#749379', '#96a85f', '#667282', '#cb9773', '#927c9c'],
      series: [{ name: model.yName, type: 'pie', radius: ['36%', '72%'], label: { color: ink }, data: model.data.map(([name, value]) => ({ name, value })) }],
    });
  } else {
    const axis = { axisLine: { lineStyle: { color: rule } }, axisLabel: { color: muted, overflow: 'truncate', width: 90 } };
    chart.setOption({
      ...base,
      grid: { left: 80, right: 28, top: 26, bottom: 48 },
      xAxis: isScatter ? { ...axis, type: 'value' } : { ...axis, type: 'category', data: model.data.map(([name]) => name ?? '—') },
      yAxis: { ...axis, type: 'value', axisLabel: { ...axis.axisLabel, formatter: (value) => format(value, model.ratio, true) }, splitLine: { lineStyle: { color: rule } } },
      series: [{
        name: model.yName,
        type: model.type,
        data: isScatter ? model.data : model.data.map(([, value]) => value),
        ...(model.type === 'line' ? { connectNulls: false, showSymbol: model.data.length < 25 } : {}),
      }],
    });
  }
  const resize = new ResizeObserver(() => chart.resize());
  resize.observe(element);
  return () => {
    resize.disconnect();
    chart.dispose();
  };
}
