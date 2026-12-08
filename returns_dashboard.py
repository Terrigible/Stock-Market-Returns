from datetime import datetime
from decimal import Decimal
from functools import reduce
from itertools import cycle
from typing import Literal, TypedDict

import dash_bootstrap_components as dbc
import numpy as np
import plotly.graph_objects as go
import polars as pl
from dash import (
    ClientsideFunction,
    Dash,
    Input,
    Output,
    State,
    callback,
    clientside_callback,
    ctx,
    no_update,
    set_props,
)
from plotly.colors import DEFAULT_PLOTLY_COLORS
from pydantic import Json, TypeAdapter, ValidationError

from funcs.calcs_numpy import compute_bootstrap_max_drawdown
from funcs.loaders_pl import (
    TickerValidationStatus,
    add_bmonth_end,
    validate_ft_ticker,
    validate_yf_ticker,
)
from layout import app_layout
from models import (
    BacktestYVar,
    BootstrapYVar,
    Currency,
    DimensionalFund,
    DistributionChartType,
    DrawdownType,
    FREDIndex,
    FundCompany,
    FundsmithFund,
    GMOFund,
    GreatLinkFund,
    IndexProvider,
    Interval,
    MASIndex,
    MSCICountryIndex,
    MSCIIndexType,
    MSCIRegionalIndex,
    MSCISize,
    MSCIStyle,
    OthersIndex,
    ReturnAnnualisation,
    ReturnDuration,
    ReturnInterval,
    RollingReturnsPresentation,
    SGSDuration,
    TaxTreatment,
    USTreasuryDuration,
    YVar,
)
from schemas import (
    AccumulationBacktestStrategy,
    AccumulationBootstrapStrategy,
    Allocation,
    BacktestStrategy,
    BootstrapStrategy,
    FtSecurity,
    FundSecurity,
    Holding,
    IndexSecurity,
    Portfolio,
    Security,
    WithdrawalBacktestStrategy,
    WithdrawalBootstrapStrategy,
    YfSecurity,
)
from update_graph import (
    GraphParams,
    GraphUpdateTrigger,
    PriceViewState,
    RelayoutData,
)

app = Dash(
    serve_locally=False,
    eager_loading=True,
    compress=True,
    external_stylesheets=[dbc.themes.BOOTSTRAP],
)

server = app.server

app.layout = app_layout


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateSecuritySelectionVisibility"
    ),
    Output("index-selection-container", "style"),
    Output("fund-selection-container", "style"),
    Output("yf-security-selection-container", "style"),
    Output("ft-security-selection-container", "style"),
    Input("security-type-selection", "value"),
    Input("security-type-selection", "options"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateIndexSelectionVisibility"
    ),
    Output("msci-index-selection-container", "style"),
    Output("fred-index-selection-container", "style"),
    Output("mas-index-selection-container", "style"),
    Output("others-index-selection-container", "style"),
    Input("index-provider-selection", "value"),
    Input("index-provider-selection", "options"),
)


@callback(
    Output("msci-index-selection", "options"),
    Output("msci-index-selection", "value"),
    Input("msci-index-type-selection", "value"),
)
def update_msci_index_options(index_type: MSCIIndexType):
    options = MSCIIndexType(index_type).indexes
    return options.to_dict(), next(iter(options))


clientside_callback(
    ClientsideFunction(
        namespace="visibility",
        function_name="updateOthersTaxTreatmentSelectionVisibility",
    ),
    Output("others-tax-treatment-selection-container", "style"),
    Input("others-index-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateFredDurationSelectionVisibility"
    ),
    Output("us-treasury-index-selection-container", "style"),
    Input("fred-index-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateMasDurationSelectionVisibility"
    ),
    Output("sgs-index-selection-container", "style"),
    Input("mas-index-selection", "value"),
)


clientside_callback(
    ClientsideFunction(namespace="toast", function_name="updateToast"),
    Output("toast", "children"),
    Output("toast", "is_open"),
    Input("toast-store", "data"),
)


@callback(
    Output("selected-securities", "value"),
    Output("selected-securities", "options"),
    Input("add-index-button", "n_clicks"),
    State("selected-securities", "value"),
    State("selected-securities", "options"),
    State("index-provider-selection", "value"),
    State("msci-index-selection", "value"),
    State("msci-size-selection", "value"),
    State("msci-style-selection", "value"),
    State("msci-tax-treatment-selection", "value"),
    State("fred-index-selection", "value"),
    State("us-treasury-duration-selection", "value"),
    State("mas-index-selection", "value"),
    State("sgs-duration-selection", "value"),
    State("others-index-selection", "value"),
    State("others-tax-treatment-selection", "value"),
)
def add_index(
    _,
    selected_securities: list[str],
    selected_securities_options: dict[str, str],
    index_provider: IndexProvider,
    msci_base_index: MSCIRegionalIndex | MSCICountryIndex,
    msci_size: MSCISize,
    msci_style: MSCIStyle,
    msci_tax_treatment: TaxTreatment,
    fred_index: FREDIndex,
    us_treasury_duration: USTreasuryDuration,
    mas_index: MASIndex,
    sgs_duration: SGSDuration,
    others_index: OthersIndex,
    others_tax_treatment: TaxTreatment,
):
    try:
        model: IndexSecurity = TypeAdapter(IndexSecurity).validate_python(
            {
                "source": index_provider,
                "msci_base_index": msci_base_index,
                "msci_size": msci_size,
                "msci_style": msci_style,
                "msci_tax_treatment": msci_tax_treatment,
                "fred_index": fred_index,
                "us_treasury_duration": us_treasury_duration,
                "mas_index": mas_index,
                "sgs_duration": sgs_duration,
                "others_index": others_index,
                "others_tax_treatment": others_tax_treatment,
            }
        )
    except ValidationError as e:
        set_props(
            "toast-store",
            {
                "data": "\n".join(
                    err["msg"]
                    for err in e.errors(
                        include_url=False,
                        include_context=False,
                        include_input=False,
                    )
                )
            },
        )
        return no_update
    index_json = model.model_dump_json(exclude_none=True)
    index_name = model.label

    if index_json in selected_securities:
        return no_update
    selected_securities.append(index_json)
    selected_securities_options.update({index_json: index_name})
    return selected_securities, selected_securities_options


class InvalidCacheEntry(TypedDict):
    status: Literal["invalid"]


class YfValidCacheEntry(TypedDict):
    status: Literal["valid"]
    ticker: str
    currency: str | None


class FtValidCacheEntry(TypedDict):
    status: Literal["valid"]
    security_json: str


type YfValidationCacheEntry = YfValidCacheEntry | InvalidCacheEntry
type FtValidationCacheEntry = FtValidCacheEntry | InvalidCacheEntry


@callback(
    Output("selected-securities", "value", allow_duplicate=True),
    Output("selected-securities", "options", allow_duplicate=True),
    Output("yf-validation-store", "data"),
    Input("add-yf-security-button", "n_clicks"),
    State("selected-securities", "value"),
    State("selected-securities", "options"),
    State("yf-security-input", "value"),
    State("yf-security-tax-treatment-selection", "value"),
    State("yf-validation-store", "data"),
    prevent_initial_call=True,
    running=[(Output("add-yf-security-button", "disabled"), True, False)],
)
def add_yf_security(
    _,
    selected_securities: list[str],
    selected_securities_options: dict[str, str],
    yf_security: str | None,
    tax_treatment: TaxTreatment,
    yf_validation_store: dict[str, YfValidationCacheEntry],
):
    if not yf_security:
        return no_update, no_update, no_update
    if ";" in yf_security:
        set_props("toast-store", {"data": "Invalid character: ;"})
        return no_update, no_update, no_update

    entry = yf_validation_store.get(yf_security)
    store_updated = False

    if entry is None:
        result = validate_yf_ticker(yf_security)
        if result["status"] == TickerValidationStatus.ERROR:
            set_props(
                "toast-store",
                {"data": "Could not verify ticker right now. Please try again."},
            )
            return no_update, no_update, no_update
        if result["status"] == TickerValidationStatus.INVALID:
            yf_validation_store[yf_security] = {"status": "invalid"}
            set_props("toast-store", {"data": "The selected ticker is not available"})
            return no_update, no_update, yf_validation_store

        validated_ticker = result["ticker"]
        currency = result["currency"]
        if currency is None:
            set_props(
                "toast-store",
                {
                    "data": "The selected ticker does not have currency information. Defaulting to USD."
                },
            )
        valid_entry: YfValidCacheEntry = {
            "status": "valid",
            "ticker": validated_ticker,
            "currency": currency,
        }
        yf_validation_store[yf_security] = valid_entry
        yf_validation_store[validated_ticker] = valid_entry
        entry = valid_entry
        store_updated = True

    if entry["status"] == "invalid":
        set_props("toast-store", {"data": "The selected ticker is not available"})
        return no_update, no_update, no_update

    new_yf_security = YfSecurity(
        ticker=entry["ticker"],
        currency=entry["currency"] or "USD",
        tax_treatment=tax_treatment,
    )
    new_yf_security_json = new_yf_security.model_dump_json(exclude_none=True)
    store_out = yf_validation_store if store_updated else no_update
    if new_yf_security_json in selected_securities:
        return no_update, no_update, store_out
    selected_securities.append(new_yf_security_json)
    if new_yf_security_json not in selected_securities_options:
        selected_securities_options[new_yf_security_json] = new_yf_security.label

    return selected_securities, selected_securities_options, store_out


@callback(
    Output("selected-securities", "value", allow_duplicate=True),
    Output("selected-securities", "options", allow_duplicate=True),
    Output("ft-validation-store", "data"),
    Input("add-ft-security-button", "n_clicks"),
    State("selected-securities", "value"),
    State("selected-securities", "options"),
    State("ft-security-input", "value"),
    State("ft-validation-store", "data"),
    prevent_initial_call=True,
    running=[(Output("add-ft-security-button", "disabled"), True, False)],
)
def add_ft_security(
    _,
    selected_securities: list[str],
    selected_securities_options: dict[str, str],
    ft_security: str | None,
    ft_validation_store: dict[str, FtValidationCacheEntry],
):
    if not ft_security:
        return no_update, no_update, no_update

    entry = ft_validation_store.get(ft_security)
    store_updated = False

    if entry is None:
        result = validate_ft_ticker(ft_security)
        if result["status"] == TickerValidationStatus.ERROR:
            set_props(
                "toast-store",
                {"data": "Could not verify ticker right now. Please try again."},
            )
            return no_update, no_update, no_update
        if result["status"] == TickerValidationStatus.INVALID:
            ft_validation_store[ft_security] = {"status": "invalid"}
            set_props("toast-store", {"data": "The selected ticker is not available"})
            return no_update, no_update, ft_validation_store

        new_ft_security = FtSecurity.from_ft_symbol_info(result["info"])
        new_ft_security_str = new_ft_security.model_dump_json(exclude_none=True)
        valid_entry: FtValidCacheEntry = {
            "status": "valid",
            "security_json": new_ft_security_str,
        }
        ft_validation_store[ft_security] = valid_entry
        ft_validation_store[new_ft_security.ticker] = valid_entry
        entry = valid_entry
        store_updated = True

    if entry["status"] == "invalid":
        set_props("toast-store", {"data": "The selected ticker is not available"})
        return no_update, no_update, no_update

    new_ft_security_str = entry["security_json"]
    store_out = ft_validation_store if store_updated else no_update
    if new_ft_security_str in selected_securities:
        return no_update, no_update, store_out
    selected_securities.append(new_ft_security_str)
    if new_ft_security_str not in selected_securities_options:
        new_ft_security = FtSecurity.model_validate_json(new_ft_security_str)
        selected_securities_options[new_ft_security_str] = new_ft_security.label

    return selected_securities, selected_securities_options, store_out


@callback(
    Output("fund-selection", "options"),
    Output("fund-selection", "value"),
    Input("fund-company-selection", "value"),
)
def update_fund_selection_options(fund_company: FundCompany):
    fund_class = FundCompany(fund_company).funds
    return fund_class.to_dict(), next(iter(fund_class))


@callback(
    Output("selected-securities", "value", allow_duplicate=True),
    Output("selected-securities", "options", allow_duplicate=True),
    Input("add-fund-button", "n_clicks"),
    State("selected-securities", "value"),
    State("selected-securities", "options"),
    State("fund-company-selection", "value"),
    State("fund-selection", "value"),
    prevent_initial_call=True,
)
def add_fund(
    _,
    selected_securities: list[str],
    selected_securities_options: dict[str, str],
    fund_company: FundCompany,
    fund: GreatLinkFund | GMOFund | FundsmithFund | DimensionalFund,
):
    fund_security: FundSecurity = TypeAdapter(FundSecurity).validate_python(
        {
            "fund_company": fund_company,
            "fund": fund,
        }
    )
    security_json = fund_security.model_dump_json(exclude_none=True)
    if security_json in selected_securities:
        return no_update
    selected_securities.append(security_json)
    selected_securities_options.update({security_json: fund_security.label})
    return selected_securities, selected_securities_options


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateSelectionVisibility"
    ),
    Output("price-selection-container", "style"),
    Output("return-selection", "style"),
    Output("rolling-return-selection-container", "style"),
    Output("calendar-return-selection-container", "style"),
    Input("y-var-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility",
        function_name="updateRollingReturnsDistributionChartTypeVisibility",
    ),
    Output("rolling-returns-distribution-chart-type-selection-container", "style"),
    Input("rolling-returns-presentation-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="options",
        function_name="updateBaselineSecuritySelectionOptions",
    ),
    Output("baseline-security-selection", "options"),
    Output("baseline-security-selection", "value"),
    Output("baseline-security-selection", "disabled"),
    Input("selected-securities", "value"),
    Input("selected-securities", "options"),
    Input("baseline-security-selection", "value"),
    prevent_initial_call=True,
)


def resolve_graph_update_trigger(
    triggered_id: str | None,
    *,
    graph_id: str,
    holdings_id: str,
    y_var_id: str,
) -> GraphUpdateTrigger:
    if triggered_id == graph_id:
        return GraphUpdateTrigger.RELAYOUT
    if triggered_id == holdings_id:
        return GraphUpdateTrigger.HOLDINGS
    if triggered_id == y_var_id:
        return GraphUpdateTrigger.Y_VAR
    return GraphUpdateTrigger.OTHER


def update_holding_graph(
    selected_holdings_strs: list[str],
    selected_holdings_options: dict[str, str],
    currency: Currency,
    adjust_for_inflation: bool,
    y_var: YVar,
    log_scale: bool,
    percent_scale: bool,
    auto_scale: bool,
    return_duration: ReturnDuration,
    return_interval: ReturnInterval,
    return_annualisation: ReturnAnnualisation,
    baseline_trace: str,
    rolling_returns_presentation: RollingReturnsPresentation,
    rolling_returns_distribution_chart_type: DistributionChartType,
    relayout_data: RelayoutData | None,
    view_state: PriceViewState | None,
    interval: Interval,
    trigger: GraphUpdateTrigger,
):
    if not selected_holdings_strs:
        return no_update, no_update
    if y_var != YVar.PRICE and trigger == GraphUpdateTrigger.RELAYOUT:
        return no_update, (None if view_state is not None else no_update)
    securities_colourmap = dict(
        zip(
            selected_holdings_options.keys(),
            cycle(DEFAULT_PLOTLY_COLORS),
        )
    )
    selected_holdings = TypeAdapter(list[Json[Holding]]).validate_python(
        selected_holdings_strs
    )
    dfs = [
        selected_security.load_series(
            interval,
            currency,
            adjust_for_inflation,
        ).rename({"price": selected_security.model_dump_json()})
        for selected_security in selected_holdings
    ]
    df = reduce(
        lambda left, right: left.join(right, on="date", how="full", coalesce=True), dfs
    ).sort("date")

    uirevision = (
        currency
        + str(adjust_for_inflation)
        + y_var
        + str(log_scale)
        + str(percent_scale)
        + str(auto_scale)
        + return_duration
        + return_interval
        + return_annualisation
        + baseline_trace
        + rolling_returns_presentation
        + rolling_returns_distribution_chart_type
    )

    relayout_data = relayout_data or {"autosize": True}

    graph_params: GraphParams = TypeAdapter(GraphParams).validate_python(
        {
            "df": df,
            "trace_colourmap": securities_colourmap,
            "y_var": y_var,
            "log_scale": log_scale,
            "percent_scale": percent_scale,
            "auto_scale": auto_scale,
            "interval": interval,
            "return_duration": return_duration,
            "return_interval": return_interval,
            "return_annualisation": return_annualisation,
            "baseline_trace": baseline_trace,
            "rolling_returns_presentation": rolling_returns_presentation,
            "rolling_returns_distribution_chart_type": rolling_returns_distribution_chart_type,
            "trigger": trigger,
            "relayout_data": relayout_data,
            "uirevision": uirevision,
            "view_state": view_state,
        }
    )

    data, layout, next_view_state = graph_params.update_graph()
    return {"data": data, "layout": layout}, next_view_state


@callback(
    Output("graph", "figure"),
    Output("graph-last-layout-state-store", "data"),
    Input("selected-securities", "value"),
    Input("selected-securities", "options"),
    Input("currency-selection", "value"),
    Input("inflation-adjustment-switch", "value"),
    Input("y-var-selection", "value"),
    Input("log-scale-switch", "value"),
    Input("percent-scale-switch", "value"),
    Input("auto-scale-switch", "value"),
    Input("return-duration-selection", "value"),
    Input("return-interval-selection", "value"),
    Input("return-annualisation-selection", "value"),
    Input("baseline-security-selection", "value"),
    Input("rolling-returns-presentation-selection", "value"),
    Input("rolling-returns-distribution-chart-type-selection", "value"),
    Input("graph", "relayoutData"),
    State("graph-last-layout-state-store", "data"),
    Input("interval-selection", "value"),
    prevent_initial_call=True,
)
def update_security_graph(
    selected_securities_strs: list[str],
    selected_securities_options: dict[str, str],
    currency: Currency,
    adjust_for_inflation: bool,
    y_var: YVar,
    log_scale: bool,
    percent_scale: bool,
    auto_scale: bool,
    return_duration: ReturnDuration,
    return_interval: ReturnInterval,
    return_annualisation: ReturnAnnualisation,
    baseline_security: str,
    rolling_returns_presentation: RollingReturnsPresentation,
    rolling_returns_distribution_chart_type: DistributionChartType,
    relayout_data: RelayoutData | None,
    view_state: PriceViewState | None,
    interval: Interval,
):
    interval = Interval.MONTHLY if y_var == YVar.CALENDAR_RETURNS else interval
    trigger = resolve_graph_update_trigger(
        ctx.triggered_id,
        graph_id="graph",
        holdings_id="selected-securities",
        y_var_id="y-var-selection",
    )
    return update_holding_graph(
        selected_securities_strs,
        selected_securities_options,
        currency,
        adjust_for_inflation,
        y_var,
        log_scale,
        percent_scale,
        auto_scale,
        return_duration,
        return_interval,
        return_annualisation,
        baseline_security,
        rolling_returns_presentation,
        rolling_returns_distribution_chart_type,
        relayout_data,
        view_state,
        interval,
        trigger,
    )


clientside_callback(
    ClientsideFunction(
        namespace="options",
        function_name="updateSecuritySelectionOptions",
    ),
    Output("portfolio-security-selection", "options"),
    Output("portfolio-security-selection", "value"),
    Input("selected-securities", "options"),
)


@callback(
    Output("portfolio-allocations", "value"),
    Output("portfolio-allocations", "options"),
    Input("add-security-button", "n_clicks"),
    Input("portfolio-allocations", "value"),
    State("portfolio-security-selection", "value"),
    State("security-weight", "value"),
    prevent_initial_call=True,
)
def add_allocation(
    _,
    portfolio_allocation_strs: list[str],
    security_str: str | None,
    weight: float | None,
):
    set_props("security-weight", {"required": False})
    portfolio = Portfolio(
        allocations=TypeAdapter(list[Json[Allocation]]).validate_python(
            portfolio_allocation_strs
        )
    )
    if ctx.triggered_id == "portfolio-allocations":
        return portfolio.to_plotly_options()

    if not security_str:
        return no_update, no_update
    if weight is None:
        set_props("security-weight", {"required": True})
        return no_update, no_update
    new_allocation = Allocation(
        security=TypeAdapter(Security).validate_json(security_str),
        weight=Decimal(weight),
    )
    if new_allocation in portfolio.allocations:
        return no_update, no_update
    portfolio.add_allocation(new_allocation=new_allocation)
    return portfolio.to_plotly_options()


clientside_callback(
    ClientsideFunction(
        namespace="update_values",
        function_name="updatePortfolioDraftState",
    ),
    Output("portfolio-weights-sum", "children"),
    Output("add-portfolio-button", "disabled"),
    Input("portfolio-allocations", "value"),
)


@callback(
    Output("portfolios", "value"),
    Output("portfolios", "options"),
    Output("portfolio-allocations", "value", allow_duplicate=True),
    Output("portfolio-allocations", "options", allow_duplicate=True),
    Input("add-portfolio-button", "n_clicks"),
    State("portfolios", "value"),
    State("portfolios", "options"),
    State("portfolio-allocations", "value"),
    prevent_initial_call=True,
)
def add_portfolio(
    _,
    portfolio_strs: list[str],
    portfolio_options: dict[str, str],
    portfolio_allocation_strs: list[str],
):
    if not portfolio_allocation_strs:
        set_props("toast-store", {"data": "Portfolio weights must sum to 100%"})
        return no_update, no_update, no_update, no_update
    portfolio = Portfolio(
        allocations=TypeAdapter(list[Json[Allocation]]).validate_python(
            portfolio_allocation_strs
        )
    )
    if sum(allocation.weight for allocation in portfolio.allocations) != Decimal(100):
        set_props("toast-store", {"data": "Portfolio weights must sum to 100%"})
        return no_update, no_update, no_update, no_update
    portfolio_str = portfolio.model_dump_json(exclude_none=True)
    if portfolio_str in portfolio_strs:
        set_props("toast-store", {"data": "This portfolio has already been added"})
        return no_update, no_update, no_update, no_update
    portfolio_strs.append(portfolio_str)
    portfolio_options.update({portfolio_str: portfolio.label})
    return (portfolio_strs, portfolio_options, [], {})


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateSelectionVisibility"
    ),
    Output("portfolio-price-selection-container", "style"),
    Output("portfolio-return-selection", "style"),
    Output("portfolio-rolling-return-selection-container", "style"),
    Output("portfolio-calendar-return-selection-container", "style"),
    Input("portfolio-y-var-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility",
        function_name="updateRollingReturnsDistributionChartTypeVisibility",
    ),
    Output(
        "portfolio-rolling-returns-distribution-chart-type-selection-container", "style"
    ),
    Input("portfolio-rolling-returns-presentation-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="options",
        function_name="updateBaselineSecuritySelectionOptions",
    ),
    Output("portfolio-baseline-security-selection", "options"),
    Output("portfolio-baseline-security-selection", "value"),
    Output("portfolio-baseline-security-selection", "disabled"),
    Input("portfolios", "value"),
    Input("portfolios", "options"),
    Input("portfolio-baseline-security-selection", "value"),
    prevent_initial_call=True,
)


@callback(
    Output("portfolio-graph", "figure"),
    Output("portfolio-graph-last-layout-state-store", "data"),
    Input("portfolios", "value"),
    State("portfolios", "options"),
    Input("portfolio-currency-selection", "value"),
    Input("portfolio-inflation-adjustment-switch", "value"),
    Input("portfolio-y-var-selection", "value"),
    Input("portfolio-log-scale-switch", "value"),
    Input("portfolio-percent-scale-switch", "value"),
    Input("portfolio-auto-scale-switch", "value"),
    Input("portfolio-return-duration-selection", "value"),
    Input("portfolio-return-interval-selection", "value"),
    Input("portfolio-return-annualisation-selection", "value"),
    Input("portfolio-baseline-security-selection", "value"),
    Input("portfolio-rolling-returns-presentation-selection", "value"),
    Input("portfolio-rolling-returns-distribution-chart-type-selection", "value"),
    Input("portfolio-graph", "relayoutData"),
    State("portfolio-graph-last-layout-state-store", "data"),
    prevent_initial_call=True,
)
def update_portfolio_graph(
    portfolio_strs: list[str],
    portfolio_options: dict[str, str],
    currency: Currency,
    adjust_for_inflation: bool,
    y_var: YVar,
    log_scale: bool,
    percent_scale: bool,
    auto_scale: bool,
    return_duration: ReturnDuration,
    return_interval: ReturnInterval,
    return_annualisation: ReturnAnnualisation,
    baseline_portfolio: str,
    rolling_returns_presentation: RollingReturnsPresentation,
    rolling_returns_distribution_chart_type: DistributionChartType,
    relayout_data: RelayoutData | None,
    view_state: PriceViewState | None,
):
    interval = Interval.MONTHLY
    trigger = resolve_graph_update_trigger(
        ctx.triggered_id,
        graph_id="portfolio-graph",
        holdings_id="portfolios",
        y_var_id="portfolio-y-var-selection",
    )
    return update_holding_graph(
        portfolio_strs,
        portfolio_options,
        currency,
        adjust_for_inflation,
        y_var,
        log_scale,
        percent_scale,
        auto_scale,
        return_duration,
        return_interval,
        return_annualisation,
        baseline_portfolio,
        rolling_returns_presentation,
        rolling_returns_distribution_chart_type,
        relayout_data,
        view_state,
        interval,
        trigger,
    )


clientside_callback(
    ClientsideFunction(
        namespace="options",
        function_name="updateStrategyPortfolioOptions",
    ),
    Output("backtest-accumulation-strategy-portfolio", "options"),
    Output("backtest-withdrawal-strategy-portfolio", "options"),
    Output("bootstrap-accumulation-strategy-portfolio", "options"),
    Output("bootstrap-withdrawal-strategy-portfolio", "options"),
    Output("backtest-accumulation-strategy-portfolio", "value"),
    Output("backtest-withdrawal-strategy-portfolio", "value"),
    Output("bootstrap-accumulation-strategy-portfolio", "value"),
    Output("bootstrap-withdrawal-strategy-portfolio", "value"),
    Input("portfolios", "options"),
    prevent_initial_call=True,
)


clientside_callback(
    ClientsideFunction(namespace="disabled", function_name="isStrategyInputInvalid"),
    Output("backtest-accumulation-add-strategy-button", "disabled"),
    Input("backtest-accumulation-strategy-portfolio", "value"),
    Input("backtest-accumulation-investment-amount-input", "value"),
    Input("backtest-accumulation-monthly-investment-input", "value"),
    Input("backtest-accumulation-dca-duration-input", "value"),
    Input("backtest-accumulation-dca-interval-input", "value"),
    Input("backtest-accumulation-coast-duration-input", "value"),
    Input("backtest-accumulation-variable-transaction-fees-input", "value"),
    Input("backtest-accumulation-fixed-transaction-fees-input", "value"),
    Input("backtest-accumulation-annualised-holding-fees-input", "value"),
)


clientside_callback(
    ClientsideFunction(namespace="disabled", function_name="isStrategyInputInvalid"),
    Output("backtest-withdrawal-add-strategy-button", "disabled"),
    Input("backtest-withdrawal-strategy-portfolio", "value"),
    Input("backtest-withdrawal-initial-capital-input", "value"),
    Input("backtest-withdrawal-coast-duration-input", "value"),
    Input("backtest-withdrawal-monthly-amount-input", "value"),
    Input("backtest-withdrawal-duration-input", "value"),
    Input("backtest-withdrawal-interval-input", "value"),
    Input("backtest-withdrawal-variable-transaction-fees-input", "value"),
    Input("backtest-withdrawal-fixed-transaction-fees-input", "value"),
    Input("backtest-withdrawal-annualised-holding-fees-input", "value"),
)


clientside_callback(
    ClientsideFunction(namespace="disabled", function_name="isStrategyInputInvalid"),
    Output("bootstrap-accumulation-add-strategy-button", "disabled"),
    Input("bootstrap-accumulation-strategy-portfolio", "value"),
    Input("bootstrap-accumulation-investment-amount-input", "value"),
    Input("bootstrap-accumulation-monthly-investment-input", "value"),
    Input("bootstrap-accumulation-dca-duration-input", "value"),
    Input("bootstrap-accumulation-dca-interval-input", "value"),
    Input("bootstrap-accumulation-coast-duration-input", "value"),
    Input("bootstrap-accumulation-variable-transaction-fees-input", "value"),
    Input("bootstrap-accumulation-fixed-transaction-fees-input", "value"),
    Input("bootstrap-accumulation-annualised-holding-fees-input", "value"),
    Input("bootstrap-accumulation-num-samples-input", "value"),
    Input("bootstrap-accumulation-avg-block-length-input", "value"),
)


clientside_callback(
    ClientsideFunction(namespace="disabled", function_name="isStrategyInputInvalid"),
    Output("bootstrap-withdrawal-add-strategy-button", "disabled"),
    Input("bootstrap-withdrawal-strategy-portfolio", "value"),
    Input("bootstrap-withdrawal-initial-capital-input", "value"),
    Input("bootstrap-withdrawal-coast-duration-input", "value"),
    Input("bootstrap-withdrawal-monthly-amount-input", "value"),
    Input("bootstrap-withdrawal-duration-input", "value"),
    Input("bootstrap-withdrawal-interval-input", "value"),
    Input("bootstrap-withdrawal-variable-transaction-fees-input", "value"),
    Input("bootstrap-withdrawal-fixed-transaction-fees-input", "value"),
    Input("bootstrap-withdrawal-annualised-holding-fees-input", "value"),
    Input("bootstrap-withdrawal-num-samples-input", "value"),
    Input("bootstrap-withdrawal-avg-block-length-input", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateStrategyDrawdownTypeVisibility"
    ),
    Output("backtest-accumulation-drawdown-type-container", "style"),
    Input("backtest-accumulation-y-var-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateStrategyDrawdownTypeVisibility"
    ),
    Output("backtest-withdrawal-drawdown-type-container", "style"),
    Input("backtest-withdrawal-y-var-selection", "value"),
)


@callback(
    Output("backtest-accumulation-strategies", "value"),
    Output("backtest-accumulation-strategies", "options"),
    Input("backtest-accumulation-add-strategy-button", "n_clicks"),
    State("backtest-accumulation-strategies", "value"),
    State("backtest-accumulation-strategies", "options"),
    State("backtest-accumulation-strategy-portfolio", "value"),
    State("backtest-accumulation-strategy-currency-selection", "value"),
    State("backtest-accumulation-investment-amount-input", "value"),
    State("backtest-accumulation-monthly-investment-input", "value"),
    State(
        "backtest-accumulation-monthly-investment-inflation-adjustment-switch", "value"
    ),
    State("backtest-accumulation-coast-duration-input", "value"),
    State("backtest-accumulation-dca-duration-input", "value"),
    State("backtest-accumulation-dca-interval-input", "value"),
    State("backtest-accumulation-variable-transaction-fees-input", "value"),
    State("backtest-accumulation-fixed-transaction-fees-input", "value"),
    State("backtest-accumulation-annualised-holding-fees-input", "value"),
    State("backtest-accumulation-portfolio-value-inflation-adjustment-switch", "value"),
    prevent_initial_call=True,
)
def update_backtest_accumulation_strategies(
    _,
    strategies: list[str],
    strategy_options: dict[str, str],
    strategy_portfolio: str,
    currency: Currency,
    investment_amount: float,
    monthly_investment: float,
    adjust_monthly_investment_for_inflation: bool,
    coast_duration: int,
    dca_duration: int,
    dca_interval: int,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_portfolio_value_for_inflation: bool,
):
    strategy = AccumulationBacktestStrategy(
        strategy_portfolio=Portfolio.model_validate_json(strategy_portfolio),
        currency=currency,
        investment_amount=investment_amount,
        monthly_investment=monthly_investment,
        adjust_monthly_investment_for_inflation=adjust_monthly_investment_for_inflation,
        coast_duration=coast_duration,
        dca_duration=dca_duration,
        dca_interval=dca_interval,
        variable_transaction_fees=variable_transaction_fees,
        fixed_transaction_fees=fixed_transaction_fees,
        annualised_holding_fees=annualised_holding_fees,
        adjust_portfolio_value_for_inflation=adjust_portfolio_value_for_inflation,
    )

    strategy_str = strategy.model_dump_json()
    strategy_name = strategy.label

    if strategy_str in strategies:
        return no_update
    strategies.append(strategy_str)
    strategy_options.update({strategy_str: strategy_name})
    return strategies, strategy_options


def update_backtest_strategy_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
    y_var: BacktestYVar,
    drawdown_type: DrawdownType,
):
    if not strategy_strs:
        return {
            "data": [],
            "layout": {
                "title": "Strategy Performance",
            },
        }
    strategies_colourmap = dict(
        zip(
            strategy_options.keys(),
            cycle(DEFAULT_PLOTLY_COLORS),
        )
    )
    dfs: dict[str, pl.DataFrame] = {}
    for strategy_str in strategy_strs:
        strategy: BacktestStrategy = TypeAdapter(BacktestStrategy).validate_json(
            strategy_str
        )
        portfolio_values = strategy.simulate()
        if index_by_start_date:
            portfolio_values = portfolio_values.with_columns(
                pl.all().exclude("date").shift(-strategy.strategy_horizon)
            )
        portfolio_values = portfolio_values.filter(
            pl.any_horizontal(pl.all().exclude("date").is_not_null())
        )
        dfs[strategy_str] = portfolio_values

    if y_var == BacktestYVar.ENDING_VALUES:
        transformed_dfs = [
            df.select("date", pl.last().alias(name)) for name, df in dfs.items()
        ]
    elif y_var == BacktestYVar.MAX_DRAWDOWN:
        if drawdown_type == DrawdownType.PERCENT:
            transformed_dfs = [
                df.drop("date")
                .transpose()
                .select((pl.all() / pl.all().cum_max() - 1).min())
                .transpose(column_names=[name])
                .insert_column(0, df.get_column("date"))
                for name, df in dfs.items()
            ]
        else:
            transformed_dfs = [
                df.drop("date")
                .transpose()
                .select((pl.all() - pl.all().cum_max()).min())
                .transpose(column_names=[name])
                .insert_column(0, df.get_column("date"))
                for name, df in dfs.items()
            ]
    else:
        raise ValueError("Invalid y_var")

    values = reduce(
        lambda a, b: a.join(b, on="date", how="full", coalesce=True), transformed_dfs
    ).sort("date")

    return {
        "data": [
            go.Scatter(
                x=values.get_column("date"),
                y=values.get_column(strategy),
                mode="lines",
                line=go.scatter.Line(color=strategies_colourmap[strategy]),
                name=strategy_options[strategy].replace("\n", "<br>"),
            )
            for strategy in values.drop("date").columns
        ],
        "layout": go.Layout(
            title="Strategy Performance",
            hovermode="x",
            showlegend=True,
            legend=go.layout.Legend(x=0, valign="top", bgcolor="rgba(255,255,255,0.5)"),
            yaxis_side="right",
            margin=go.layout.Margin(t=90, b=30, l=10, r=90, autoexpand=True),
        ),
    }


@callback(
    Output("backtest-accumulation-strategy-graph", "figure"),
    Input("backtest-accumulation-strategies", "value"),
    State("backtest-accumulation-strategies", "options"),
    Input("backtest-accumulation-index-by-start-date", "value"),
    Input("backtest-accumulation-y-var-selection", "value"),
    Input("backtest-accumulation-drawdown-type-selection", "value"),
    prevent_initial_call=True,
)
def update_backtest_accumulation_strategy_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
    y_var: BacktestYVar,
    drawdown_type: DrawdownType,
):
    return update_backtest_strategy_graph(
        strategy_strs,
        strategy_options,
        index_by_start_date,
        y_var,
        drawdown_type,
    )


def show_backtest_strategy_modal(
    clicked_date_str: str,
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
):
    if not clicked_date_str:
        return False, {}

    clicked_date_expr = pl.lit(clicked_date_str).str.to_datetime().dt.date()

    strategies_colourmap = dict(
        zip(strategy_options.keys(), cycle(DEFAULT_PLOTLY_COLORS))
    )

    traces = []
    for strategy_str in strategy_strs:
        strategy: BacktestStrategy = TypeAdapter(BacktestStrategy).validate_json(
            strategy_str
        )
        portfolio_values = strategy.simulate()
        portfolio_values = portfolio_values.filter(
            pl.any_horizontal(pl.all().exclude("date").is_not_null())
        )
        end_date_expr = (
            add_bmonth_end(clicked_date_expr, strategy.strategy_horizon)
            if index_by_start_date
            else clicked_date_expr
        )
        matching = portfolio_values.filter(pl.col("date") == end_date_expr)
        if matching.is_empty():
            continue

        dates = (
            pl.DataFrame()
            .select(
                add_bmonth_end(
                    end_date_expr, pl.int_range(-strategy.strategy_horizon, 1)
                ).alias("date")
            )
            .get_column("date")
        )

        traces.append(
            go.Scatter(
                x=dates,
                y=matching.drop("date").transpose().get_column("column_0"),
                mode="lines",
                line=go.scatter.Line(color=strategies_colourmap[strategy_str]),
                name=strategy_options[strategy_str].replace("\n", "<br>"),
            )
        )

    if not traces:
        return False, {}

    title = pl.select(clicked_date_expr.dt.strftime("%b %Y").alias("date")).item()

    return True, {
        "data": traces,
        "layout": go.Layout(
            title=f"Portfolio Value {'from' if index_by_start_date else 'ending'} {title}",
            hovermode="x",
            showlegend=True,
            legend=go.layout.Legend(x=0, valign="top", bgcolor="rgba(255,255,255,0.5)"),
            yaxis_side="right",
            margin=go.layout.Margin(t=90, b=30, l=10, r=90, autoexpand=True),
        ),
    }


class Point(TypedDict):
    x: str


class ClickData(TypedDict):
    points: list[Point]


def resolve_backtest_point_selection(
    *,
    triggered_by_click: bool,
    click_data: ClickData | None,
    index_by_start_date: bool,
    metric_label: str,
) -> tuple[str | None, str, bool]:
    if not triggered_by_click or not click_data or not click_data.get("points"):
        return None, f"Click a data point to view {metric_label.lower()}", True

    clicked_date = datetime.fromisoformat(click_data["points"][0]["x"])
    date_str = clicked_date.strftime("%b %Y")
    date_qualifier = "from" if index_by_start_date else "ending"
    return (
        clicked_date.isoformat(),
        f"View {metric_label} {date_qualifier} {date_str}",
        False,
    )


@callback(
    Output("backtest-accumulation-strategy-clicked-date-store", "data"),
    Output("backtest-accumulation-strategy-show-details-button", "children"),
    Output("backtest-accumulation-strategy-show-details-button", "disabled"),
    Input("backtest-accumulation-strategy-graph", "clickData"),
    Input("backtest-accumulation-strategies", "value"),
    Input("backtest-accumulation-index-by-start-date", "value"),
    prevent_initial_call=True,
)
def handle_backtest_accumulation_strategy_graph_interaction(
    click_data: ClickData | None,
    _,
    index_by_start_date: bool,
):
    return resolve_backtest_point_selection(
        triggered_by_click=ctx.triggered_id == "backtest-accumulation-strategy-graph",
        click_data=click_data,
        index_by_start_date=index_by_start_date,
        metric_label="Portfolio Growth",
    )


@callback(
    Output("backtest-accumulation-strategy-modal", "is_open"),
    Output("backtest-accumulation-strategy-modal-graph", "figure"),
    Input("backtest-accumulation-strategy-show-details-button", "n_clicks"),
    State("backtest-accumulation-strategy-clicked-date-store", "data"),
    State("backtest-accumulation-strategies", "value"),
    State("backtest-accumulation-strategies", "options"),
    State("backtest-accumulation-index-by-start-date", "value"),
    prevent_initial_call=True,
)
def show_backtest_accumulation_strategy_modal(
    _,
    clicked_date_str: str,
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
):
    return show_backtest_strategy_modal(
        clicked_date_str,
        strategy_strs,
        strategy_options,
        index_by_start_date,
    )


@callback(
    Output("backtest-withdrawal-strategies", "value"),
    Output("backtest-withdrawal-strategies", "options"),
    Input("backtest-withdrawal-add-strategy-button", "n_clicks"),
    State("backtest-withdrawal-strategies", "value"),
    State("backtest-withdrawal-strategies", "options"),
    State("backtest-withdrawal-strategy-portfolio", "value"),
    State("backtest-withdrawal-strategy-currency-selection", "value"),
    State("backtest-withdrawal-initial-capital-input", "value"),
    State("backtest-withdrawal-coast-duration-input", "value"),
    State("backtest-withdrawal-monthly-amount-input", "value"),
    State("backtest-withdrawal-monthly-inflation-adjustment-switch", "value"),
    State("backtest-withdrawal-duration-input", "value"),
    State("backtest-withdrawal-interval-input", "value"),
    State("backtest-withdrawal-variable-transaction-fees-input", "value"),
    State("backtest-withdrawal-fixed-transaction-fees-input", "value"),
    State("backtest-withdrawal-annualised-holding-fees-input", "value"),
    State("backtest-withdrawal-portfolio-value-inflation-adjustment-switch", "value"),
    prevent_initial_call=True,
)
def update_backtest_withdrawal_strategies(
    _,
    strategies: list[str],
    strategy_options: dict[str, str],
    strategy_portfolio: str,
    currency: Currency,
    initial_capital: float,
    coast_duration: int,
    monthly_withdrawal: float,
    adjust_withdrawals_for_inflation: bool,
    withdrawal_duration: int,
    withdrawal_interval: int,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_portfolio_value_for_inflation: bool,
):
    strategy = WithdrawalBacktestStrategy(
        strategy_portfolio=Portfolio.model_validate_json(strategy_portfolio),
        currency=currency,
        initial_capital=initial_capital,
        coast_duration=coast_duration,
        monthly_withdrawal=monthly_withdrawal,
        adjust_withdrawals_for_inflation=adjust_withdrawals_for_inflation,
        adjust_portfolio_value_for_inflation=adjust_portfolio_value_for_inflation,
        withdrawal_duration=withdrawal_duration,
        withdrawal_interval=withdrawal_interval,
        variable_transaction_fees=variable_transaction_fees,
        fixed_transaction_fees=fixed_transaction_fees,
        annualised_holding_fees=annualised_holding_fees,
    )

    strategy_str = strategy.model_dump_json()
    strategy_name = strategy.label

    if strategy_str in strategies:
        return no_update
    strategies.append(strategy_str)
    strategy_options.update({strategy_str: strategy_name})
    return strategies, strategy_options


@callback(
    Output("backtest-withdrawal-strategy-graph", "figure"),
    Input("backtest-withdrawal-strategies", "value"),
    State("backtest-withdrawal-strategies", "options"),
    Input("backtest-withdrawal-index-by-start-date", "value"),
    Input("backtest-withdrawal-y-var-selection", "value"),
    Input("backtest-withdrawal-drawdown-type-selection", "value"),
    prevent_initial_call=True,
)
def update_backtest_withdrawal_strategy_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
    y_var: BacktestYVar,
    drawdown_type: DrawdownType,
):
    return update_backtest_strategy_graph(
        strategy_strs,
        strategy_options,
        index_by_start_date,
        y_var,
        drawdown_type,
    )


@callback(
    Output("backtest-withdrawal-strategy-clicked-date-store", "data"),
    Output("backtest-withdrawal-strategy-show-details-button", "children"),
    Output("backtest-withdrawal-strategy-show-details-button", "disabled"),
    Input("backtest-withdrawal-strategy-graph", "clickData"),
    Input("backtest-withdrawal-strategies", "value"),
    Input("backtest-withdrawal-index-by-start-date", "value"),
    prevent_initial_call=True,
)
def handle_backtest_withdrawal_strategy_graph_interaction(
    click_data: ClickData | None,
    _,
    index_by_start_date: bool,
):
    return resolve_backtest_point_selection(
        triggered_by_click=ctx.triggered_id == "backtest-withdrawal-strategy-graph",
        click_data=click_data,
        index_by_start_date=index_by_start_date,
        metric_label="Portfolio Value",
    )


@callback(
    Output("backtest-withdrawal-strategy-modal", "is_open"),
    Output("backtest-withdrawal-strategy-modal-graph", "figure"),
    Input("backtest-withdrawal-strategy-show-details-button", "n_clicks"),
    State("backtest-withdrawal-strategy-clicked-date-store", "data"),
    State("backtest-withdrawal-strategies", "value"),
    State("backtest-withdrawal-strategies", "options"),
    State("backtest-withdrawal-index-by-start-date", "value"),
    prevent_initial_call=True,
)
def show_backtest_withdrawal_strategy_modal(
    _,
    clicked_date_str: str,
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    index_by_start_date: bool,
):
    return show_backtest_strategy_modal(
        clicked_date_str,
        strategy_strs,
        strategy_options,
        index_by_start_date,
    )


QUANTILE_KEYS = [0.01, 0.05, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99]
BANDS = [(0.01, 0.99, 0.15), (0.05, 0.95, 0.25), (0.25, 0.75, 0.40)]


def _build_quantile_fan_traces(
    months: np.ndarray,
    quantiles: dict[float, np.ndarray],
    color: str,
    strategy_name: str,
) -> list[go.Scatter]:
    traces = []
    for lo, hi, opacity in BANDS:
        traces.append(
            go.Scatter(
                x=months,
                y=quantiles[lo],
                mode="lines",
                line={"width": 0},
                legendgroup=strategy_name,
                showlegend=False,
                hoverinfo="skip",
            )
        )
        traces.append(
            go.Scatter(
                x=months,
                y=quantiles[hi],
                mode="lines",
                line={"width": 0},
                fill="tonexty",
                fillcolor=color.replace("rgb(", "rgba(").rstrip(")") + f", {opacity})",
                legendgroup=strategy_name,
                showlegend=False,
                hoverinfo="skip",
            )
        )
    customdata = np.column_stack(
        [
            quantiles[0.99],
            quantiles[0.95],
            quantiles[0.75],
            quantiles[0.50],
            quantiles[0.25],
            quantiles[0.05],
            quantiles[0.01],
        ]
    )
    traces.append(
        go.Scatter(
            x=months,
            y=quantiles[0.50],
            mode="lines",
            line={"color": color, "width": 2},
            name=strategy_name.replace("\n", "<br>"),
            legendgroup=strategy_name,
            customdata=customdata,
            hovertemplate=(
                "p99: %{customdata[0]:$,.0f}<br>"
                "p95: %{customdata[1]:$,.0f}<br>"
                "p75: %{customdata[2]:$,.0f}<br>"
                "<b>p50: %{customdata[3]:$,.0f}</b><br>"
                "p25: %{customdata[4]:$,.0f}<br>"
                "p5: %{customdata[5]:$,.0f}<br>"
                "p1: %{customdata[6]:$,.0f}"
            ),
            showlegend=True,
        )
    )
    return traces


@callback(
    Output("bootstrap-accumulation-strategies", "value"),
    Output("bootstrap-accumulation-strategies", "options"),
    Input("bootstrap-accumulation-add-strategy-button", "n_clicks"),
    State("bootstrap-accumulation-strategies", "value"),
    State("bootstrap-accumulation-strategies", "options"),
    State("bootstrap-accumulation-strategy-portfolio", "value"),
    State("bootstrap-accumulation-strategy-currency-selection", "value"),
    State("bootstrap-accumulation-investment-amount-input", "value"),
    State("bootstrap-accumulation-monthly-investment-input", "value"),
    State(
        "bootstrap-accumulation-monthly-investment-inflation-adjustment-switch", "value"
    ),
    State("bootstrap-accumulation-coast-duration-input", "value"),
    State("bootstrap-accumulation-dca-duration-input", "value"),
    State("bootstrap-accumulation-dca-interval-input", "value"),
    State("bootstrap-accumulation-variable-transaction-fees-input", "value"),
    State("bootstrap-accumulation-fixed-transaction-fees-input", "value"),
    State("bootstrap-accumulation-annualised-holding-fees-input", "value"),
    State(
        "bootstrap-accumulation-portfolio-value-inflation-adjustment-switch", "value"
    ),
    State("bootstrap-accumulation-num-samples-input", "value"),
    State("bootstrap-accumulation-avg-block-length-input", "value"),
    prevent_initial_call=True,
)
def update_bootstrap_accumulation_strategies(
    _,
    strategies: list[str],
    strategy_options: dict[str, str],
    strategy_portfolio: str,
    currency: Currency,
    investment_amount: float,
    monthly_investment: float,
    adjust_monthly_investment_for_inflation: bool,
    coast_duration: int,
    dca_duration: int,
    dca_interval: int,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_portfolio_value_for_inflation: bool,
    num_samples: int,
    avg_block_len: float,
):
    strategy = AccumulationBootstrapStrategy(
        strategy_portfolio=Portfolio.model_validate_json(strategy_portfolio),
        currency=currency,
        investment_amount=investment_amount,
        monthly_investment=monthly_investment,
        adjust_monthly_investment_for_inflation=adjust_monthly_investment_for_inflation,
        coast_duration=coast_duration,
        dca_duration=dca_duration,
        dca_interval=dca_interval,
        variable_transaction_fees=variable_transaction_fees,
        fixed_transaction_fees=fixed_transaction_fees,
        annualised_holding_fees=annualised_holding_fees,
        adjust_portfolio_value_for_inflation=adjust_portfolio_value_for_inflation,
        num_bootstrap_samples=num_samples,
        avg_block_length=avg_block_len,
    )

    strategy_str = strategy.model_dump_json()
    strategy_name = strategy.label

    if strategy_str in strategies:
        return no_update
    strategies.append(strategy_str)
    strategy_options.update({strategy_str: strategy_name})
    return strategies, strategy_options


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateBootstrapLogScaleVisibility"
    ),
    Output("bootstrap-accumulation-log-scale-switch", "style"),
    Input("bootstrap-accumulation-y-var-selection", "value"),
)


clientside_callback(
    ClientsideFunction(
        namespace="visibility", function_name="updateBootstrapLogScaleVisibility"
    ),
    Output("bootstrap-withdrawal-log-scale-switch", "style"),
    Input("bootstrap-withdrawal-y-var-selection", "value"),
)


def update_bootstrap_strategy_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    y_var: BootstrapYVar,
    log_scale: bool,
):
    if not strategy_strs:
        return {
            "data": [],
            "layout": {
                "title": "Strategy Performance",
            },
        }
    strategies_colourmap = dict(
        zip(strategy_options.keys(), cycle(DEFAULT_PLOTLY_COLORS))
    )
    all_traces = []
    for strategy_str in strategy_strs:
        strategy: BootstrapStrategy = TypeAdapter(BootstrapStrategy).validate_json(
            strategy_str
        )
        portfolio_values = strategy.simulate()
        months = np.arange(strategy.strategy_horizon + 1)
        if y_var == BootstrapYVar.PORTFOLIO_VALUES:
            values = portfolio_values
        else:
            values = compute_bootstrap_max_drawdown(portfolio_values)
        quantiles = dict(zip(QUANTILE_KEYS, np.quantile(values, QUANTILE_KEYS, axis=0)))
        all_traces.extend(
            _build_quantile_fan_traces(
                months,
                quantiles,
                strategies_colourmap[strategy_str],
                strategy_options[strategy_str],
            )
        )

    return {
        "data": all_traces,
        "layout": go.Layout(
            title="Strategy Performance",
            xaxis_title="Month",
            yaxis_title="Portfolio Value ($)"
            if y_var == BootstrapYVar.PORTFOLIO_VALUES
            else "Max Drawdown ($)",
            hovermode="x",
            showlegend=True,
            legend=go.layout.Legend(x=0, valign="top", bgcolor="rgba(255,255,255,0.5)"),
            yaxis_side="right",
            yaxis_type="log"
            if y_var == BootstrapYVar.PORTFOLIO_VALUES and log_scale
            else "linear",
            margin=go.layout.Margin(t=90, b=30, l=10, r=90, autoexpand=True),
        ),
    }


@callback(
    Output("bootstrap-accumulation-graph", "figure"),
    Input("bootstrap-accumulation-strategies", "value"),
    State("bootstrap-accumulation-strategies", "options"),
    Input("bootstrap-accumulation-y-var-selection", "value"),
    Input("bootstrap-accumulation-log-scale-switch", "value"),
    prevent_initial_call=True,
)
def update_bootstrap_accumulation_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    y_var: BootstrapYVar,
    log_scale: bool,
):
    return update_bootstrap_strategy_graph(
        strategy_strs, strategy_options, y_var, log_scale
    )


@callback(
    Output("bootstrap-withdrawal-strategies", "value"),
    Output("bootstrap-withdrawal-strategies", "options"),
    Input("bootstrap-withdrawal-add-strategy-button", "n_clicks"),
    State("bootstrap-withdrawal-strategies", "value"),
    State("bootstrap-withdrawal-strategies", "options"),
    State("bootstrap-withdrawal-strategy-portfolio", "value"),
    State("bootstrap-withdrawal-strategy-currency-selection", "value"),
    State("bootstrap-withdrawal-initial-capital-input", "value"),
    State("bootstrap-withdrawal-coast-duration-input", "value"),
    State("bootstrap-withdrawal-monthly-amount-input", "value"),
    State("bootstrap-withdrawal-monthly-inflation-adjustment-switch", "value"),
    State("bootstrap-withdrawal-duration-input", "value"),
    State("bootstrap-withdrawal-interval-input", "value"),
    State("bootstrap-withdrawal-variable-transaction-fees-input", "value"),
    State("bootstrap-withdrawal-fixed-transaction-fees-input", "value"),
    State("bootstrap-withdrawal-annualised-holding-fees-input", "value"),
    State("bootstrap-withdrawal-num-samples-input", "value"),
    State("bootstrap-withdrawal-avg-block-length-input", "value"),
    State("bootstrap-withdrawal-portfolio-value-inflation-adjustment-switch", "value"),
    prevent_initial_call=True,
)
def update_bootstrap_withdrawal_strategies(
    _,
    strategies: list[str],
    strategy_options: dict[str, str],
    strategy_portfolio: str,
    currency: Currency,
    initial_capital: float,
    coast_duration: int,
    monthly_withdrawal: float,
    adjust_withdrawals_for_inflation: bool,
    withdrawal_duration: int,
    withdrawal_interval: int,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    num_samples: int,
    avg_block_len: float,
    adjust_portfolio_value_for_inflation: bool,
):
    strategy = WithdrawalBootstrapStrategy(
        strategy_portfolio=Portfolio.model_validate_json(strategy_portfolio),
        currency=currency,
        initial_capital=initial_capital,
        coast_duration=coast_duration,
        monthly_withdrawal=monthly_withdrawal,
        adjust_withdrawals_for_inflation=adjust_withdrawals_for_inflation,
        adjust_portfolio_value_for_inflation=adjust_portfolio_value_for_inflation,
        withdrawal_duration=withdrawal_duration,
        withdrawal_interval=withdrawal_interval,
        variable_transaction_fees=variable_transaction_fees,
        fixed_transaction_fees=fixed_transaction_fees,
        annualised_holding_fees=annualised_holding_fees,
        num_bootstrap_samples=num_samples,
        avg_block_length=avg_block_len,
    )

    strategy_str = strategy.model_dump_json()
    strategy_name = strategy.label

    if strategy_str in strategies:
        return no_update
    strategies.append(strategy_str)
    strategy_options.update({strategy_str: strategy_name})
    return strategies, strategy_options


@callback(
    Output("bootstrap-withdrawal-graph", "figure"),
    Input("bootstrap-withdrawal-strategies", "value"),
    State("bootstrap-withdrawal-strategies", "options"),
    Input("bootstrap-withdrawal-y-var-selection", "value"),
    Input("bootstrap-withdrawal-log-scale-switch", "value"),
    prevent_initial_call=True,
)
def update_bootstrap_withdrawal_graph(
    strategy_strs: list[str],
    strategy_options: dict[str, str],
    y_var: BootstrapYVar,
    log_scale: bool,
):
    return update_bootstrap_strategy_graph(
        strategy_strs,
        strategy_options,
        y_var,
        log_scale,
    )


if __name__ == "__main__":
    app.run()
