import type { RuntimeAssetReader, RuntimeFamily } from "./RuntimeFamily";
import { TDX_LOCAL_BOARD_KLINE_READER } from "./TdxLocalBoardKline";
import { TDX_BOARD_ROSTER_READER } from "./TdxBoardRoster";
import { TDX_LOCAL_ETF_KLINE_READER } from "./TdxLocalEtfKline";
import { TDX_ETF_LIST_FAMILY } from "./TdxEtfListFamily";
import { TDX_LOCAL_INDEX_KLINE_READER } from "./TdxLocalIndexKline";
import { TDX_OFFICIAL_INDEX_READER } from "./TdxOfficialIndexRoster";
import { TDX_FAMILY } from "./TdxDailyFamily";
import { TDX_ROSTER_FAMILY } from "./TdxRosterFamily";
import { TRADING_CALENDAR_FAMILY } from "./TradingCalendarFamily";
import { tdxLivePeriodicRead } from "./TdxLivePeriodicRead";

// New non-Macro families register leaf adapters here; App and the global
// workbench render them through the same path without family-specific routes.
export const RUNTIME_FAMILIES: readonly RuntimeFamily[] = [
  TDX_FAMILY,
  TDX_ROSTER_FAMILY,
  TRADING_CALENDAR_FAMILY,
  TDX_ETF_LIST_FAMILY,
];

const TDX_READERS_WITH_PERIODIC = [
  [TDX_BOARD_ROSTER_READER, "sector-list"],
  [TDX_LOCAL_BOARD_KLINE_READER, "sector-daily"],
  [TDX_LOCAL_ETF_KLINE_READER, "etf-daily"],
  [TDX_OFFICIAL_INDEX_READER, "index-list"],
  [TDX_LOCAL_INDEX_KLINE_READER, "index-daily"],
] as const;

export const READ_ONLY_RUNTIME_ASSET_READERS: readonly RuntimeAssetReader[] =
  TDX_READERS_WITH_PERIODIC.map(([reader]) => reader);

export const PERIODIC_READ_FAMILIES: readonly RuntimeFamily[] =
  TDX_READERS_WITH_PERIODIC.map(([reader, kind]) =>
    tdxLivePeriodicRead(reader, kind),
  );
