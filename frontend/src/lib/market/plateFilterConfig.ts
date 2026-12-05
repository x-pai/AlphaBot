/**
 * 后端下发的板块过滤规则（唯一真相源：backend/app/config/market_filter.json）。
 *
 * 由 client.ts 在加载 /market/source-info 时写入；任何市场数据读取都会先等待 source-info，
 * 所以过滤规则在数据处理前就已就绪。本模块不依赖其他市场模块，避免 client ↔ strategy 循环引用。
 */
export type PlateFilterRules = {
  excludeExact: string[];
  /** 正则 source 字符串（JS / Python 通用写法），加载时编译 */
  excludePatterns: string[];
  deweightPatterns: string[];
  whitelist: string[];
  deweight: number;
};

let serverRules: PlateFilterRules | null = null;

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string');
}

/** 结构不合法时忽略（保留上一次的规则），不让损坏的配置清空过滤 */
export function setServerPlateFilter(value: unknown): void {
  if (typeof value !== 'object' || value === null) return;
  const rules = value as Partial<PlateFilterRules>;
  if (
    !isStringArray(rules.excludeExact) || !isStringArray(rules.excludePatterns)
    || !isStringArray(rules.deweightPatterns) || !isStringArray(rules.whitelist)
    || typeof rules.deweight !== 'number'
  ) return;
  serverRules = {
    excludeExact: rules.excludeExact,
    excludePatterns: rules.excludePatterns,
    deweightPatterns: rules.deweightPatterns,
    whitelist: rules.whitelist,
    deweight: rules.deweight,
  };
}

export function getServerPlateFilter(): PlateFilterRules | null {
  return serverRules;
}
