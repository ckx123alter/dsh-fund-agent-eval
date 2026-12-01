const traceQueryCriteria = (() => {
    const labels = {
      fund_selection:'基金筛选', fund_analysis:'基金分析', manager_selection:'经理筛选', manager_analysis:'经理分析',
      company_selection:'公司筛选', company_analysis:'公司分析', ok:'完成', partial:'部分完成', completed:'已完成', failed:'失败',
      trading_scope:'交易范围', annualized_volatility:'年化波动率', interval_return:'区间收益率', maximum_drawdown:'最大回撤率',
      'class.second':'二级分类', size:'规模', concept:'概念', 'concept.ratio':'概念占比', 'fund.product.etf_related':'ETF 相关产品',
      name:'名称','fund.latest_size':'最新基金规模','fund.heavy_stocks':'重仓股票',basic_info:'基本信息',
      'fund_manager.managed_funds':'在管基金','fund_company.product_structure':'旗下产品结构',funds:'旗下基金',
      P1D:'近一日', P1W:'近一周', P1M:'近一个月', P3M:'近三个月', P6M:'近六个月',
      P1Y:'近一年', P3Y:'近三年', P5Y:'近五年', YTD:'今年以来', asc:'升序', desc:'降序',
      eq:'=', lte:'≤', gte:'≥', lt:'<', gt:'>', in:'属于', 'tool.call':'工具调用','tool.execute':'执行工具',
      'model.call':'模型调用','data.http':'数据查询','entity.resolve':'实体解析','entity.search':'实体搜索',
      'entity.review':'实体核对','entity.review.decode':'解析核对结果','entity.reference.store':'保存实体引用'
    };
    function label(value) {
      const key = String(value ?? '');
      return Object.hasOwn(labels,key) ? labels[key] : key;
    }
    function obj(v) {
        return v && typeof v === 'object' && !Array.isArray(v) ? v : {};
    }
    function list(v) { return Array.isArray(v) ? v : []; }
    function fmt(v) {
        return typeof v === 'string' ? v : JSON.stringify(v, null, 2) ?? '';
    }
    function condition(value) {
      const node = obj(value);
      if (value && typeof value === 'object' && !Array.isArray(value) && !Object.keys(node).length) return '无附加条件';
      for (const [key, join] of [['all',' 且 '],['any',' 或 ']]) {
        if (Array.isArray(node[key])) {
          const parts = node[key].map(condition);
          return parts.length > 1 ? '（'+parts.join(join)+'）' : parts[0] || '无条件';
        }
      }
      if (node.rule) return label(node.rule);
      if (!node.field) return fmt(value);
      const field = [obj(node.object).name,label(node.field),label(node.period)].filter(Boolean).join(' ');
      const val = Array.isArray(node.value) ? node.value.join('、') : fmt(node.value);
      return [field,label(node.op),val+String(node.unit ?? '')].filter(Boolean).join(' ');
    }
    function timeParts(time) {
      const parts=[];
      if (time?.period) parts.push('期间：'+label(time.period));
      if (time?.as_of) parts.push('截至：'+time.as_of);
      if (time?.from) parts.push('起始：'+time.from);
      if (time?.to) parts.push('结束：'+time.to);
      return parts;
    }
    function queryCriteria(v) {
      const out=[];
      const analysis=obj(v.analysis);
      if (typeof v.goal === 'string' && v.goal.trim()) out.push(['目标',v.goal,['goal']]);
      if (v.where) out.push(['筛选',condition(v.where),['where']]);
      for (const [i,entry] of list(v.groups).entries()) {
        const group=obj(entry);
        const parts=[];
        if (group.label) parts.push(group.label);
        if (group.where) parts.push(condition(group.where));
        if (group.count!=null) parts.push('数量：'+group.count);
        if (parts.length) out.push(['分组',parts.join('；'),['groups',i]]);
      }
      for (const [i,entry] of list(v.entities).entries()) {
        const entity=obj(entry);
        const parts=[];
        if (entity.name) parts.push(entity.name);
        if (entity.code && entity.code!==entity.name) parts.push('代码：'+entity.code);
        if (entity.qualifier) parts.push(entity.qualifier);
        if (parts.length) out.push(['对象',parts.join('；'),['entities',i]]);
      }
      const globalTime=timeParts(analysis.time);
      if (globalTime.length) out.push(['查询时间',globalTime.join('；'),['analysis','time']]);
      for (const [i,req] of list(analysis.requests).entries()) {
        const r=obj(req);
        const parts=[];
        if (r.text) parts.push(r.text);
        if (r.field) parts.push(r.text ? '字段：'+r.field : label(r.field));
        if (r.category) parts.push('类别：'+label(r.category));
        parts.push(...timeParts(r.time));
        if (r.scope) parts.push('范围：'+r.scope);
        if (typeof r.require_complete==='boolean') parts.push('要求完整：'+(r.require_complete?'是':'否'));
        out.push(['查询项',parts.join('；') || fmt(r),['analysis','requests',i]]);
      }
      for (const [i,entry] of list(v.sort).entries()) {
        const s=obj(entry);
        out.push(['排序',[obj(s.object).name,label(s.field),label(s.period),label(s.dir)].filter(Boolean).join(' '),['sort',i]]);
      }
      if (v.count != null) out.push(['数量',String(v.count),['count']]);
      for (const [i,gap] of list(v.gaps).entries()) out.push(['能力缺口',gap,['gaps',i]]);
      for (const [i,gap] of list(analysis.gaps).entries()) {
        if (!list(v.gaps).includes(gap)) out.push(['能力缺口',gap,['analysis','gaps',i]]);
      }
      return out;
    }
    return {label, obj, list, fmt, queryCriteria};
})();
