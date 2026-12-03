"""Dashboard spec v2: the ``heatmap`` visual (x × y grid, colour on the cell).

Synthetic data only: four workshops, six products, eight weeks; some
product × workshop pairs are never made. The dataset read is mocked at
``apowerb.bi.spec.sources.load_dataset``.
"""

from __future__ import annotations

from unittest.mock import patch

import pandas as pd
import pytest

from apowerb.bi.spec import engine, sources
from apowerb.bi.spec.models import (
    ColorScale,
    DashboardDataRequest,
    FilterSpec,
    MeasureSpec,
    SeriesSpec,
    ThresholdSpec,
    VisualSpec,
)
from apowerb.bi.spec.validate import validate_spec
from tests.helpers.bi_spec_data import OWNER, build_dashboard, dataset_source

WORKSHOPS = ["W1", "W2", "W3", "W4"]
PRODUCTS = ["P1", "P2", "P3", "P4", "P5", "P6"]
# (product, workshop) -> (produced per week, rejected per week); absent = never made
MADE = {
    ("P1", "W1"): (100, 10),
    ("P1", "W2"): (50, 1),
    ("P2", "W1"): (200, 4),
    ("P2", "W3"): (10, 5),
    ("P3", "W2"): (80, 8),
    ("P3", "W4"): (40, 2),
    ("P4", "W3"): (300, 3),
    ("P5", "W4"): (20, 1),
    ("P6", "W1"): (5, 0),
}
WEEKS = 8


def production() -> pd.DataFrame:
    dates = pd.date_range("2025-01-06", periods=WEEKS, freq="7D")
    rows = [
        {
            "semaine": d,
            "produit": p,
            "atelier": w,
            "produit_qte": float(q),
            "rebut": float(r),
        }
        for d in dates
        for (p, w), (q, r) in MADE.items()
    ]
    return pd.DataFrame(rows)


MEASURES = [
    MeasureSpec(
        name="rebuts", label="Pièces rebutées", expr="SUM(rebut)", format="integer"
    ),
    MeasureSpec(
        name="taux",
        label="Taux de rebut",
        format="percent",
        expr="SUM(rebut) / NULLIF(SUM(produit_qte), 0)",
        thresholds=ThresholdSpec(direction="lower_is_better", good=0.03, warn=0.06),
    ),
    MeasureSpec(
        name="taux_min",
        label="Taux (≥ 100 pièces)",
        format="percent",
        expr="CASE WHEN SUM(produit_qte) >= 100 THEN SUM(rebut) / SUM(produit_qte) END",
    ),
]

FILTERS = [
    FilterSpec(
        id="periode",
        label="Période",
        field="semaine",
        type="relative_period",
        default="all",
    ),
    FilterSpec(id="atelier", label="Atelier", field="atelier", type="select"),
    FilterSpec(id="produit", label="Produit", field="produit", type="select"),
]


def heatmap(key: str = "rebuts", **kw) -> VisualSpec:
    series = kw.pop("series", None) or [SeriesSpec(key=key)]
    return VisualSpec(
        type="heatmap", source="prod", x="atelier", y="produit", series=series, **kw
    )


def dashboard(visual: VisualSpec):
    return build_dashboard(
        {"h": visual}, source=dataset_source("prod", measures=MEASURES), filters=FILTERS
    )


@pytest.fixture(autouse=True)
def _fresh_caches():
    engine.clear_caches()
    yield
    engine.clear_caches()


async def compute(visual: VisualSpec, df: pd.DataFrame | None = None, **filters):
    frame = production() if df is None else df

    async def fake_load(dataset_id, owner, sheet=None):
        return frame

    with patch.object(sources, "load_dataset", fake_load):
        res = await engine.compute_dashboard(
            dashboard(visual), DashboardDataRequest(filters=filters), owner=OWNER
        )
    comp = res.components["h"]
    assert comp.error is None, comp.error
    return comp


def cells(comp) -> dict[tuple[str, str], float]:
    return {(r["y"], r["x"]): r["value"] for r in comp.rows}


class TestHeatmapGrid:
    async def test_one_row_per_present_cell_with_the_measure_value(self):
        comp = await compute(heatmap())
        assert comp.type == "heatmap"
        assert cells(comp) == {k: float(r * WEEKS) for k, (_, r) in MADE.items()}

    async def test_absent_pairs_are_not_cells(self):
        comp = await compute(heatmap())
        assert ("P4", "W1") not in cells(comp)

    async def test_axes_list_only_present_categories(self):
        comp = await compute(heatmap())
        assert comp.heatmap is not None
        assert sorted(comp.heatmap.x_values) == WORKSHOPS
        assert sorted(comp.heatmap.y_values) == PRODUCTS

    async def test_cell_label_uses_the_measure_format(self):
        comp = await compute(heatmap("taux"))
        by = {(r["y"], r["x"]): r for r in comp.rows}
        assert by[("P1", "W1")]["value"] == pytest.approx(0.10)
        assert "%" in by[("P1", "W1")]["label"]

    async def test_domain_is_min_and_max_of_the_cells(self):
        comp = await compute(heatmap())
        values = [float(r * WEEKS) for (_, r) in MADE.values()]
        assert comp.heatmap.min == min(values)
        assert comp.heatmap.max == max(values)


class TestHeatmapRatios:
    async def test_rate_is_a_ratio_of_sums_per_cell(self):
        comp = await compute(heatmap("taux"))
        assert cells(comp)[("P2", "W3")] == pytest.approx(0.5)

    async def test_null_cells_from_the_measure_are_left_out(self):
        # taux_min is NULL below 100 pieces: P2×W3 (80 pieces) and P6×W1 (40) disappear
        comp = await compute(heatmap("taux_min"))
        assert ("P2", "W3") not in cells(comp)
        assert ("P6", "W1") not in cells(comp)
        assert ("P1", "W1") in cells(comp)


class TestHeatmapRanking:
    async def test_rows_ranked_by_the_cell_measure_over_the_row(self):
        comp = await compute(heatmap(sort="value_desc"))
        # rejected per product over the period: P1 11, P2 9, P3 10, P4 3, P5 1, P6 0 (x WEEKS)
        assert comp.heatmap.y_values == ["P1", "P3", "P2", "P4", "P5", "P6"]

    async def test_top_n_keeps_the_first_rows_by_rank_by(self):
        # rank by rejected pieces, show the rate: the same products as the volume map
        comp = await compute(
            heatmap("taux", rank_by="rebuts", sort="value_desc", top_n=3)
        )
        assert comp.heatmap.y_values == ["P1", "P3", "P2"]
        assert {y for (y, _) in cells(comp)} == {"P1", "P2", "P3"}

    async def test_rank_by_a_ratio_is_the_row_ratio_not_a_sum_of_cells(self):
        # row rates: P3 10/120 = 8.3 %, P1 11/150 = 7.3 %, P5 1/20 = 5 %, P2 9/210 = 4.3 %
        # (a mean of the cell rates would put P2 first: (2 % + 50 %) / 2)
        comp = await compute(
            heatmap("rebuts", rank_by="taux", sort="value_desc", top_n=3)
        )
        assert comp.heatmap.y_values == ["P3", "P1", "P5"]

    async def test_columns_follow_the_kept_rows(self):
        # top 1 product (P1) is made in W1 and W2 only: W3 and W4 are not columns
        comp = await compute(heatmap(rank_by="rebuts", sort="value_desc", top_n=1))
        assert sorted(comp.heatmap.x_values) == ["W1", "W2"]


class TestHeatmapFilters:
    async def test_a_filter_on_x_leaves_a_single_column(self):
        comp = await compute(heatmap(), atelier="W3")
        assert comp.heatmap.x_values == ["W3"]
        assert sorted(comp.heatmap.y_values) == ["P2", "P4"]

    async def test_a_filter_on_another_dimension_drops_the_empty_columns(self):
        # P4 is only made in W3: no empty W1/W2/W4 columns
        comp = await compute(heatmap(), produit="P4")
        assert comp.heatmap.x_values == ["W3"]
        assert cells(comp) == {("P4", "W3"): float(3 * WEEKS)}

    async def test_period_filter_applies_to_the_cells(self):
        comp = await compute(heatmap(), periode="2w")
        assert cells(comp)[("P1", "W1")] == pytest.approx(10 * 2)


class TestHeatmapColours:
    async def test_thresholds_colour_each_cell(self):
        comp = await compute(
            heatmap(series=[SeriesSpec(key="taux", use_thresholds=True)])
        )
        by = {(r["y"], r["x"]): r for r in comp.rows}
        assert by[("P1", "W1")]["color"] == "bad"  # 10 %
        assert by[("P2", "W1")]["color"] == "good"  # 2 %

    async def test_colour_scale_is_echoed_with_its_bounds(self):
        scale = ColorScale(scheme="sequential", higher_is="bad", min=0, max=100)
        comp = await compute(heatmap(color_scale=scale))
        assert comp.heatmap.min == 0
        assert comp.heatmap.max == 100

    async def test_no_colour_key_without_rules(self):
        comp = await compute(heatmap())
        assert all("color" not in r for r in comp.rows)


class TestHeatmapCap:
    async def test_too_many_cells_are_cut_with_a_warning(self, monkeypatch):
        from apowerb.bi.spec import visuals

        monkeypatch.setattr(visuals, "MAX_HEATMAP_CELLS", 4)
        comp = await compute(heatmap(sort="value_desc"))
        assert len(comp.rows) <= 4
        assert any("4" in w for w in comp.meta.warnings)


class TestHeatmapValidation:
    def errors(self, visual: VisualSpec) -> list[str]:
        return validate_spec(dashboard(visual))

    def test_valid_spec_has_no_error(self):
        assert self.errors(heatmap(rank_by="rebuts")) == []

    def test_y_is_required(self):
        v = heatmap()
        v.y = None
        assert any("`y`" in e for e in self.errors(v))

    def test_x_is_required(self):
        v = heatmap()
        v.x = None
        assert any("`x`" in e for e in self.errors(v))

    def test_one_series_is_required(self):
        v = heatmap()
        v.series = []
        assert any("série" in e for e in self.errors(v))

    def test_unknown_rank_by_is_reported(self):
        assert any("rank_by" in e for e in self.errors(heatmap(rank_by="inconnue")))

    async def test_missing_y_is_a_component_error_not_a_crash(self):
        v = heatmap()
        v.y = None

        async def fake_load(dataset_id, owner, sheet=None):
            return production()

        with patch.object(sources, "load_dataset", fake_load):
            res = await engine.compute_dashboard(
                dashboard(v), DashboardDataRequest(), owner=OWNER
            )
        assert res.components["h"].error


class TestHeatmapAgentSummary:
    async def test_summary_gives_shape_and_extreme_cells_not_grid_order(self):
        from types import SimpleNamespace

        from apowerb.tools_store.portfolio.bi_dashboard_tools import (
            _summarize_components,
        )

        comp = await compute(heatmap())
        response = SimpleNamespace(components={"h": comp})
        dash = SimpleNamespace(components=[])
        brief, errors = _summarize_components(dash, response, detail=False)
        assert errors == {}
        assert (
            brief[0]["rows_y"] == 6
            and brief[0]["columns_x"] == 4
            and brief[0]["cells"] == len(MADE)
        )
        assert brief[0]["max_cell"]["y"] == "P1" and brief[0]["max_cell"]["x"] == "W1"
        assert "sample" not in brief[0]
        full, _ = _summarize_components(dash, response, detail=True)
        assert full[0]["top_cells"][0] == brief[0]["max_cell"]
        assert len(full[0]["top_cells"]) <= 10

    def test_tool_docs_name_the_heatmap(self):
        from apowerb.tools_store.portfolio import bi_dashboard_tools as t

        assert "heatmap" in t.tool_bi_create_dashboard.__doc__
        assert "heatmap" in t.tool_bi_patch_dashboard.__doc__


class TestHeatmapNaturalOrder:
    @staticmethod
    def numbered() -> pd.DataFrame:
        df = production()
        names = {"W1": "Bay 1000", "W2": "Bay 200", "W3": "Bay 30", "W4": "Bay 1100"}
        prods = {
            "P1": "Part 10",
            "P2": "Part 9",
            "P3": "Part 100",
            "P4": "Part 2",
            "P5": "Part 1",
            "P6": "Part 20",
        }
        return df.assign(
            atelier=df["atelier"].map(names), produit=df["produit"].map(prods)
        )

    async def test_columns_in_natural_order(self):
        comp = await compute(heatmap(), df=self.numbered())
        assert comp.heatmap.x_values == ["Bay 30", "Bay 200", "Bay 1000", "Bay 1100"]

    async def test_rows_by_label_in_natural_order(self):
        comp = await compute(heatmap(sort="x_asc"), df=self.numbered())
        assert comp.heatmap.y_values == [
            "Part 1",
            "Part 2",
            "Part 9",
            "Part 10",
            "Part 20",
            "Part 100",
        ]


class TestHeatmapAxisTitles:
    async def test_axis_titles_come_from_the_filter_labels(self):
        comp = await compute(heatmap())
        assert comp.heatmap.x_label == "Atelier"
        assert comp.heatmap.y_label == "Produit"

    async def test_value_label_is_the_cell_measure_label(self):
        comp = await compute(heatmap("taux"))
        assert comp.heatmap.value_label == "Taux de rebut"

    async def test_a_declared_field_label_wins_over_the_filter_label(self):
        from apowerb.bi.spec.models import FieldSpec

        src = dataset_source("prod", measures=MEASURES).model_copy(
            update={"fields": [FieldSpec(name="atelier", label="Workshop")]}
        )
        dash = build_dashboard({"h": heatmap()}, source=src, filters=FILTERS)
        frame = production()

        async def fake_load(dataset_id, owner, sheet=None):
            return frame

        with patch.object(sources, "load_dataset", fake_load):
            res = await engine.compute_dashboard(
                dash, DashboardDataRequest(filters={}), owner=OWNER
            )
        assert res.components["h"].heatmap.x_label == "Workshop"

    async def test_without_any_label_the_field_name_is_humanised(self):
        bare = [f for f in FILTERS if f.id == "periode"]
        dash = build_dashboard(
            {"h": heatmap()},
            source=dataset_source("prod", measures=MEASURES),
            filters=bare,
        )
        frame = production()

        async def fake_load(dataset_id, owner, sheet=None):
            return frame

        with patch.object(sources, "load_dataset", fake_load):
            res = await engine.compute_dashboard(
                dash, DashboardDataRequest(filters={}), owner=OWNER
            )
        assert res.components["h"].heatmap.y_label == "Produit"


class TestNaturalOrderHelpers:
    def test_by_label_keeps_empty_labels_last_in_both_directions(self):
        from apowerb.bi.spec.visuals import _by_label

        df = pd.DataFrame({"y": ["Bay 2", None, "Bay 10", "Bay 1"]})
        asc = list(_by_label(df, "y")["y"])
        desc = list(_by_label(df, "y", ascending=False)["y"])
        assert asc[:3] == ["Bay 1", "Bay 2", "Bay 10"] and pd.isna(asc[3])
        assert desc[:3] == ["Bay 10", "Bay 2", "Bay 1"] and pd.isna(desc[3])
