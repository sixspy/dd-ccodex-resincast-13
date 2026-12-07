/* 固化页状态口径：正式入住栏空着就是空房，影子条只算预约，不得标成已占房。 */
function rcBayDisplayStatus(bay) {
  if (!bay) return '空闲';
  if (bay.status === '固化中' && bay.current_job_id) return '固化中';
  if (bay.shadow_held === true || bay.display_status === '影子预约') return '影子预约';
  return '空闲';
}

const CureDesk = {
  props: ['items'],
  template: `
    <div class="rc-card"><h2>固化房位</h2>
      <table class="rc-table"><thead><tr><th>房位</th><th>区域</th><th>探头</th><th>状态</th><th>加热排</th></tr></thead>
      <tbody><tr v-for="b in items" :key="b.id">
        <td>{{ b.bay_code }}</td><td>{{ b.zone }}</td>
        <td>{{ b.probe_ok ? '正常' : '断线' }}</td>
        <td>{{ rcBayDisplayStatus(b) }}</td>
        <td>{{ (b.status === '固化中' && b.current_job_id) ? '已通电' : '未通电' }}</td>
      </tr></tbody></table>
      <p class="rc-hint">影子预约不等于已占房：正式入住栏空着时该房位仍按空房计。</p>
    </div>`
};
