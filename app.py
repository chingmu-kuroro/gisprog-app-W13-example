"""W13 範例：TDX YouBike 監控 App（臺中市），W12 的即時頁＋W13 新增的歷史頁。

- 即時頁：資料怎麼來寫在 tdx.py（token 快取、全站共用的 10 分鐘快取、開發模式、失敗處理）。
- 歷史頁：資料怎麼來寫在 history.py（DuckDB 查 data/history/ 的 Parquet 快照，參數化查詢）。
這個檔案只負責畫面。換縣市時，改下面的「縣市」與「縣市名稱」兩行，以及 history.py 的「縣市」。

在終端機執行：
- 開發模式（讀快照，不扣點）：solara run app.py --no-open
- 即時模式（會呼叫 TDX）：TDX_MODE=live solara run app.py --no-open
"""

import threading
from datetime import datetime
from pathlib import Path

import ipyleaflet  # leafmap 已一併安裝，不用另外寫進 requirements.txt
import ipywidgets  # Solara 已一併安裝
import leafmap.leafmap as leafmap  # ipyleaflet 後端：Solara 原生支援的 widget
import plotly.graph_objects as go
import solara
import solara.server.settings

import history
import tdx

縣市 = "Taichung"  # TDX 的縣市代碼，例如 Kaohsiung、PingtungCounty
縣市名稱 = "臺中市"
檢查秒數 = 60  # 頁面開著時，每 60 秒看一次全站快取有沒有更新（不是每 60 秒呼叫 API）

# 臺灣通用電子地圖（內政部國土測繪中心 WMTS）
底圖網址 = "https://wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{z}/{y}/{x}"
底圖出處 = "臺灣通用電子地圖 © 內政部國土測繪中心"

# 手機版面的 CSS（沿用 HW5）：把 app.py 旁邊的 assets 資料夾加進 Solara 的素材路徑
solara.server.settings.assets.extra_locations.append(str(Path(__file__).parent / "assets"))

# 四種狀態的樣式：顏色取自色盲友善的 Okabe–Ito 配色，
# 而且用「實心／空心／虛線、大小」再區分一次，不只靠顏色。
狀態們 = ["空車", "滿站", "暫停營運", "正常"]
狀態樣式 = {
    "空車": {"radius": 7, "color": "#000000", "weight": 1, "fillColor": "#D55E00", "fillOpacity": 0.95},
    "滿站": {"radius": 7, "color": "#0072B2", "weight": 3, "fillColor": "#FFFFFF", "fillOpacity": 0.7},
    "暫停營運": {"radius": 5, "color": "#000000", "weight": 1.5, "dashArray": "2 3", "fillOpacity": 0},
    "正常": {"radius": 4, "color": "#777777", "weight": 1, "fillColor": "#CCCCCC", "fillOpacity": 0.8},
}
圖例 = {
    "空車：實心橘色大點": "D55E00",
    "滿站：空心藍色粗圈": "0072B2",
    "暫停營運：黑色虛線圈": "000000",
    "正常：灰色小點": "CCCCCC",
}


def use_定時檢查(秒數):
    """頁面開著時，每隔「秒數」回傳一個新的數字，讓頁面重新向快取要資料。

    計時器跟著這個使用者的頁面：頁面關閉，Solara 結束這個工作階段時就會停止。
    斷線（手機切到背景、網路中斷）時，Solara 預設會保留工作階段 24 小時，計時器也會繼續跑，
    所以 Dockerfile 設了 SOLARA_KERNEL_CULL_TIMEOUT=2m：斷線 2 分鐘就結束。
    """
    次數, 設定次數 = solara.use_state(0)

    def 計時(取消: threading.Event):
        while not 取消.wait(秒數):  # 等「秒數」秒；頁面關閉時 取消 會被設定，迴圈結束
            設定次數(lambda n: n + 1)

    solara.use_thread(計時, dependencies=[])
    return 次數


def 轉成GeoJSON(表):
    """把站點表格轉成 GeoJSON。注意座標順序是 [經度, 緯度]。"""
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [列.經度, 列.緯度]},
                "properties": {
                    "站名": 列.站名,
                    "狀態": 列.狀態,
                    "可借車": None if 列.可借車 is None else str(列.可借車),
                    "可還空位": None if 列.可還空位 is None else str(列.可還空位),
                },
            }
            for 列 in 表.astype(object).where(表.notna(), None).itertuples()
        ],
    }


@solara.component
def 站點地圖(表, 資料時間):
    """四種狀態各一個圖層。地圖只建一次；資料更新時只換圖層內容，使用者縮放的位置不會跑掉。"""

    def 建立地圖():
        m = leafmap.Map(
            center=[表["緯度"].median(), 表["經度"].median()],
            zoom=12,
            height="520px",
            # 一定要給 name：leafmap 建地圖時會找「有名稱的圖層」，一個都沒有就會出錯。
            basemap=ipyleaflet.TileLayer(url=底圖網址, attribution=底圖出處, max_zoom=19, name="臺灣通用電子地圖"),
            draw_control=False,
            measure_control=False,
            toolbar_control=False,
            search_control=False,
        )
        m.layers[0].name = "臺灣通用電子地圖"  # leafmap 會把第一個圖層命名為 OpenStreetMap，改回正確名稱

        # 點站點時，右下角顯示站名與車數
        資訊 = ipywidgets.HTML("點站點看站名與車數")
        m.add(ipyleaflet.WidgetControl(widget=資訊, position="bottomright"))

        def 顯示站點(feature, **kwargs):
            p = feature["properties"]
            資訊.value = f"<b>{p['站名']}</b><br>{p['狀態']}：可借車 {p['可借車']}，可還空位 {p['可還空位']}"

        # 直接用 ipyleaflet 的 GeoJSON 圖層（leafmap 的 add_geojson 遇到沒有任何站的圖層會出錯，
        # 例如彰化縣、雲林縣沒有可還空位資料，永遠沒有滿站）。
        for 狀態 in reversed(狀態們):  # 後加的圖層在上面：空車、滿站畫在最上層
            圖層 = ipyleaflet.GeoJSON(
                data={"type": "FeatureCollection", "features": []}, point_style=狀態樣式[狀態], name=狀態
            )
            圖層.on_click(顯示站點)
            m.add(圖層)
        m.add_legend(title="站點狀態", legend_dict=圖例, position="topright")  # 右下角留給站點資訊
        return m

    m = solara.use_memo(建立地圖, dependencies=[])

    def 更新圖層():
        for 圖層 in m.layers:
            if 圖層.name in 狀態們:
                圖層.data = 轉成GeoJSON(表[表["狀態"] == 圖層.name])

    solara.use_effect(更新圖層, dependencies=[資料時間])  # 資料時間變了才換圖層內容
    solara.display(m)


@solara.component
def 資料狀態(結果):
    """告訴使用者：這是什麼時候的資料、從哪裡來、下次什麼時候更新、有沒有出問題。"""
    資料時間 = 結果["資料時間"]
    if 結果["抓取時間"] is None:
        原因 = 結果["錯誤"] or "開發模式（環境變數 TDX_MODE 不是 live）"
        solara.Warning(f"目前顯示的是 {資料時間:%Y-%m-%d %H:%M} 的快照，不是即時資料。原因：{原因}")
        return
    if 結果["錯誤"]:
        分鐘 = int((datetime.now(tdx.TW) - 結果["抓取時間"]).total_seconds() // 60)
        solara.Warning(
            f"{結果['錯誤']}。畫面上是 {分鐘} 分鐘前取得的資料（資料時間 {資料時間:%m/%d %H:%M}），"
            f"不是最新狀況。下次嘗試約 {結果['下次更新']:%H:%M}。"
        )
    else:
        solara.Info(
            f"資料時間 {資料時間:%m/%d %H:%M}（TDX 平臺更新時間）；"
            f"本站 {結果['抓取時間']:%H:%M:%S} 取得，下次更新約 {結果['下次更新']:%H:%M}。"
            f"資料每 {tdx.快取分鐘} 分鐘更新一次，不是每秒即時。"
        )


@solara.component
def 摘要指標(表):
    """各狀態的站數，以及占營運中站數的比例。"""
    營運中 = int((表["狀態"] != "暫停營運").sum())
    with solara.ColumnsResponsive(6, medium=3):
        for 狀態 in 狀態們:
            站數 = int((表["狀態"] == 狀態).sum())
            比例 = "" if 狀態 == "暫停營運" or 營運中 == 0 else f"（{站數 / 營運中:.0%}）"
            with solara.Card(margin=0):
                solara.Markdown(f"**{狀態}**\n\n## {站數:,} 站{比例}")


@solara.component
def 即時頁():
    solara.Title(f"{縣市名稱} YouBike 即時監控")
    次數 = use_定時檢查(檢查秒數)
    結果 = solara.use_memo(lambda: tdx.取得即時資料(縣市), dependencies=[次數])
    表 = 結果["表"]

    solara.Markdown(f"# {縣市名稱} YouBike 即時監控")
    資料狀態(結果)
    摘要指標(表)
    solara.Markdown("空車：可借車為 0。滿站：可還空位為 0。比例的分母是營運中的站（不含暫停營運）。")
    站點地圖(表, 結果["資料時間"])

    solara.Markdown("## 空車與滿站的站")
    有問題 = 表[表["狀態"].isin(["空車", "滿站"])].sort_values("狀態", key=lambda s: s.map(狀態們.index))
    solara.DataFrame(有問題[["站名", "狀態", "可借車", "可還空位", "車柱數"]].reset_index(drop=True), items_per_page=10)

    solara.Markdown(
        f"資料來源：運輸資料流通服務平臺（TDX）公共自行車站點與即時車位資料，"
        f"依政府資料開放授權條款第 1 版使用。底圖：臺灣通用電子地圖，© 內政部國土測繪中心。  \n"
        f"本次啟動後呼叫 TDX {結果['呼叫次數']} 次；即時資料中有 {結果['沒有座標']} 站在站點資料裡找不到座標，未畫在地圖上。"
    )


def 小時圖(表, 鄉鎮):
    """一個鄉鎮各小時的空車比例（長條）和全縣市（折線）。橫軸標出每個小時有幾次快照。"""
    標籤 = [f"{列.小時} 點（{列.快照數} 次）" for 列 in 表.itertuples()]
    圖 = go.Figure()
    圖.add_bar(x=標籤, y=表["空車比例"], name=鄉鎮, marker_color="#D55E00",
              text=[f"{v:.0%}" for v in 表["空車比例"]], textposition="inside", insidetextanchor="end")
    圖.add_scatter(x=標籤, y=表["全縣市比例"], name=f"{縣市名稱}全部", mode="lines+markers",
                  line={"color": "#0072B2", "dash": "dash"}, marker={"symbol": "diamond", "size": 10})
    圖.update_layout(
        title=f"{鄉鎮}各小時的空車比例", yaxis_tickformat=".0%", yaxis_title="空車比例", yaxis_rangemode="tozero",
        height=360, margin={"l": 50, "r": 10, "t": 50, "b": 40}, legend={"orientation": "h", "y": -0.2},
    )
    return 圖


@solara.component
def 歷史頁():
    solara.Title(f"{縣市名稱} YouBike 歷史")
    概況 = solara.use_memo(history.資料概況, dependencies=[])
    鄉鎮們 = solara.use_memo(history.鄉鎮清單, dependencies=[])
    鄉鎮, 設定鄉鎮 = solara.use_state(鄉鎮們[0])
    最少站數, 設定最少站數 = solara.use_state(30)

    solara.Markdown(f"# {縣市名稱} YouBike：過去的空車情況")
    solara.Warning(
        f"這一頁不是即時資料：{概況['開始']:%Y-%m-%d %H:%M} 到 {概況['結束']:%H:%M}，"
        f"共 {概況['快照數']} 次快照（W10 每 10 分鐘收集一次），只有一個平日早上。"
        "資料存在 repo 的 data/history/，不會自動更新。"
    )
    solara.Markdown("空車：可借車為 0。只算正常營運的站；空車比例 = 空車的站次 ÷ 站次（一站出現在一次快照算一站次）。")

    solara.Markdown("## 選一個鄉鎮市區")
    solara.Select(label="鄉鎮市區", values=鄉鎮們, value=鄉鎮, on_value=設定鄉鎮)
    表 = history.鄉鎮小時(鄉鎮)  # 鄉鎮用 ? 傳進 SQL，見 history.py
    with solara.ColumnsResponsive(12, large=[7, 5]):
        solara.FigurePlotly(小時圖(表, 鄉鎮))
        with solara.Column():
            solara.DataFrame(表)
            solara.Markdown("只有 1 次快照的小時（7 點、10 點），比例比較不穩定。")

    solara.Markdown(f"## {鄉鎮}最常空車的站")
    solara.DataFrame(history.鄉鎮站點(鄉鎮), items_per_page=10)

    solara.Markdown("## 各區排行（不分小時）")
    solara.SliderInt("只列站數至少幾站的區", value=最少站數, on_value=設定最少站數, min=1, max=100)
    solara.DataFrame(history.各區排行(最少站數), items_per_page=10)

    solara.Markdown(
        f"資料來源：運輸資料流通服務平臺（TDX）公共自行車即時車位資料（{概況['開始']:%Y-%m-%d} 收集）與站點資料，"
        "依政府資料開放授權條款第 1 版使用；鄉鎮市區界：內政部國土測繪中心。"
        f"資料共 {概況['列數']:,} 列（站次），用 DuckDB 查詢。"
    )


@solara.component
def Layout(children=[]):
    """所有頁面共用的外框：上方的「即時」「歷史」按鈕。

    Solara 1.62 內建的分頁會用網址當名稱（顯示成 HOME、HISTORY），所以關掉內建分頁（navigation=False），自己放按鈕。
    """
    目前, _ = solara.use_route()
    with solara.AppLayout(navigation=False, color="#17406A"):
        with solara.AppBar():
            for 路由 in routes:
                with solara.Link("/" + 路由.path.strip("/")):
                    solara.Button(路由.label, text=True, outlined=路由.path == 目前.path, style={"color": "white"})
        solara.Column(children=children)


# 兩個頁面。"/" 的 layout 會套用到所有頁面。切到別頁時，即時頁的計時器會跟著停止。
routes = [
    solara.Route(path="/", component=即時頁, label="即時", layout=Layout),
    solara.Route(path="history", component=歷史頁, label="歷史"),
]
