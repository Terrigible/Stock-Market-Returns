import numpy as np
from numba import bool_, float64, int64, njit, void


def accumulation_uses_cash_returns(
    monthly_investment: float,
    dca_duration: int,
    dca_interval: int,
) -> bool:
    """Return whether accumulation can enter the pending-cash accrual sub-state."""
    return monthly_investment > 0 and dca_duration > 1 and dca_interval > 1


@njit(
    void(
        float64[:],
        float64[:],
        float64[:],
        float64[:],
        float64[:],
        int64,
        int64,
        int64,
        float64,
        float64,
        bool_,
        float64,
        float64,
        bool_,
    )
)
def _simulate_accumulation_path(
    out: np.ndarray,
    monthly_returns_with_fees: np.ndarray,
    cpi_mom: np.ndarray,
    cpi_deflator: np.ndarray,
    cash_returns: np.ndarray,
    dca_duration: int,
    dca_interval: int,
    strategy_horizon: int,
    initial_portfolio_value: float,
    initial_monthly_amount: float,
    adjust_monthly_investment_for_inflation: bool,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    adjust_portfolio_value_for_inflation: bool,
) -> None:
    """Run accumulation phases (DCA with pending/invest/exit-flush -> Coast) for one path."""
    out[0] = initial_portfolio_value
    share_value = initial_portfolio_value
    funds_to_invest = 0.0
    monthly_amount = initial_monthly_amount

    # Phase 1: DCA (pending cash accrues interest until invest interval or DCA exit flush)
    for t in range(1, dca_duration + 1):
        share_value *= monthly_returns_with_fees[t]
        if (t > 1) and adjust_monthly_investment_for_inflation:
            monthly_amount *= cpi_mom[t]
        funds_to_invest += monthly_amount
        is_invest_step = (t % dca_interval == 0) or (t == dca_duration)
        if is_invest_step:
            if funds_to_invest > 0.0:
                share_value += (
                    funds_to_invest * (1.0 - variable_transaction_fees)
                    - fixed_transaction_fees
                )
            funds_to_invest = 0.0
        else:
            funds_to_invest *= 1.0 + cash_returns[t]
        out[t] = share_value + funds_to_invest

    # Phase 2: Coast
    for t in range(dca_duration + 1, strategy_horizon + 1):
        share_value *= monthly_returns_with_fees[t]
        out[t] = share_value

    if adjust_portfolio_value_for_inflation:
        out[:] /= cpi_deflator


@njit(
    void(
        float64[:],
        float64[:],
        float64[:],
        float64[:],
        int64,
        int64,
        int64,
        float64,
        float64,
        float64,
        float64,
        bool_,
        bool_,
    )
)
def _simulate_withdrawal_path(
    out: np.ndarray,
    monthly_returns_with_fees: np.ndarray,
    cpi_mom: np.ndarray,
    cpi_deflator: np.ndarray,
    coast_duration: int,
    strategy_horizon: int,
    withdrawal_interval: int,
    initial_portfolio_value: float,
    initial_monthly_withdrawal: float,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    adjust_withdrawals_for_inflation: bool,
    adjust_portfolio_value_for_inflation: bool,
) -> None:
    """Run withdrawal phases (Coast -> Withdrawing -> absorbing Depleted) for one path."""
    out[0] = initial_portfolio_value
    share_value = initial_portfolio_value
    withdrawal_amount = initial_monthly_withdrawal * withdrawal_interval

    # Phase 1: Coast
    for t in range(1, coast_duration + 1):
        share_value *= monthly_returns_with_fees[t]
        if adjust_withdrawals_for_inflation:
            withdrawal_amount *= cpi_mom[t]
        out[t] = share_value

    # Phase 2: Withdrawing (transitions to absorbing Depleted state when share_value <= 0)
    for index, t in enumerate(range(coast_duration + 1, strategy_horizon + 1)):
        share_value *= monthly_returns_with_fees[t]
        if adjust_withdrawals_for_inflation:
            withdrawal_amount *= cpi_mom[t]
        if index % withdrawal_interval == 0:
            months_left = strategy_horizon - t + 1
            batch_months = min(withdrawal_interval, months_left)
            amount = withdrawal_amount * batch_months / withdrawal_interval
            share_value -= (
                amount * (1.0 + variable_transaction_fees) + fixed_transaction_fees
            )
            if share_value <= 0.0:
                out[t:] = 0.0
                break
        out[t] = share_value

    if adjust_portfolio_value_for_inflation:
        out[:] /= cpi_deflator


@njit(
    float64[:, :](
        float64[:],
        int64,
        int64,
        int64,
        float64,
        float64,
        bool_,
        float64,
        float64,
        float64,
        bool_,
        float64[:],
        float64[:],
    )
)
def calculate_dca_portfolio_value_with_fees_and_interest_vector(
    monthly_returns: np.ndarray,
    dca_duration: int,
    dca_interval: int,
    strategy_horizon: int,
    initial_portfolio_value: float,
    initial_monthly_amount: float,
    adjust_monthly_investment_for_inflation: bool,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_portfolio_value_for_inflation: bool,
    cpi: np.ndarray,
    cash_returns: np.ndarray,
):
    res = np.full((monthly_returns.shape[0], strategy_horizon + 1), np.nan)
    monthly_returns_with_fees = (1 + monthly_returns) * (
        1 - annualised_holding_fees
    ) ** (1 / 12)
    for i in range(strategy_horizon, len(monthly_returns)):
        sample_slice = slice(i - strategy_horizon, i + 1)
        sample_monthly_returns = monthly_returns_with_fees[sample_slice]
        sample_cash_returns = cash_returns[sample_slice]
        sample_cpi = cpi[sample_slice]
        sample_cpi_mom = sample_cpi / np.roll(sample_cpi, 1)
        sample_cpi_deflator = sample_cpi / sample_cpi[0]
        _simulate_accumulation_path(
            res[i],
            sample_monthly_returns,
            sample_cpi_mom,
            sample_cpi_deflator,
            sample_cash_returns,
            dca_duration,
            dca_interval,
            strategy_horizon,
            initial_portfolio_value,
            initial_monthly_amount,
            adjust_monthly_investment_for_inflation,
            variable_transaction_fees,
            fixed_transaction_fees,
            adjust_portfolio_value_for_inflation,
        )
    return res


@njit(
    float64[:, :](
        float64[:],
        int64,
        int64,
        int64,
        float64,
        float64,
        float64[:],
        float64,
        float64,
        float64,
        bool_,
        bool_,
    )
)
def calculate_withdrawal_portfolio_value_with_fees_vector(
    monthly_returns: np.ndarray,
    coast_duration: int,
    strategy_horizon: int,
    withdrawal_interval: int,
    initial_portfolio_value: float,
    initial_monthly_withdrawal: float,
    cpi: np.ndarray,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_withdrawals_for_inflation: bool,
    adjust_portfolio_value_for_inflation: bool,
):
    monthly_returns_with_fees = (1 + monthly_returns) * (
        1 - annualised_holding_fees
    ) ** (1 / 12)
    res = np.full((monthly_returns.shape[0], strategy_horizon + 1), np.nan)
    for i in range(strategy_horizon, len(monthly_returns)):
        sample_slice = slice(i - strategy_horizon, i + 1)
        sample_monthly_returns = monthly_returns_with_fees[sample_slice]
        sample_cpi = cpi[sample_slice]
        sample_cpi_mom = sample_cpi / np.roll(sample_cpi, 1)
        sample_cpi_deflator = sample_cpi / sample_cpi[0]
        _simulate_withdrawal_path(
            res[i],
            sample_monthly_returns,
            sample_cpi_mom,
            sample_cpi_deflator,
            coast_duration,
            strategy_horizon,
            withdrawal_interval,
            initial_portfolio_value,
            initial_monthly_withdrawal,
            variable_transaction_fees,
            fixed_transaction_fees,
            adjust_withdrawals_for_inflation,
            adjust_portfolio_value_for_inflation,
        )
    return res


@njit(int64[:, :](int64, int64, int64, float64))
def generate_bootstrap_indices(
    num_samples: int,
    sample_length: int,
    n_data: int,
    avg_block_length: float,
):
    res = np.empty((num_samples, sample_length), dtype=np.int64)
    p = 1.0 / avg_block_length
    log_1_minus_p = np.log(1.0 - p)
    for s in range(num_samples):
        pos = 0
        while pos < sample_length:
            i = np.random.randint(0, n_data)
            u = 1 - np.random.random()
            block_len = min(int(np.log(u) / log_1_minus_p) + 1, sample_length - pos)
            for j in range(block_len):
                res[s, pos + j] = (i + j) % n_data
            pos += block_len
    return res


@njit(
    float64[:, :](
        float64[:],
        float64[:],
        float64[:],
        int64[:, :],
        int64,
        int64,
        int64,
        float64,
        float64,
        bool_,
        float64,
        float64,
        float64,
        bool_,
    )
)
def simulate_bootstrap_accumulation(
    monthly_returns: np.ndarray,
    cpi: np.ndarray,
    cash_returns: np.ndarray,
    bootstrap_indices: np.ndarray,
    dca_duration: int,
    dca_interval: int,
    strategy_horizon: int,
    initial_portfolio_value: float,
    initial_monthly_amount: float,
    adjust_monthly_investment_for_inflation: bool,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_portfolio_value_for_inflation: bool,
) -> np.ndarray:
    num_samples = bootstrap_indices.shape[0]
    res = np.zeros((num_samples, strategy_horizon + 1))
    monthly_returns_with_fees = (1.0 + monthly_returns) * (
        1.0 - annualised_holding_fees
    ) ** (1.0 / 12.0)
    for s in range(num_samples):
        idx = bootstrap_indices[s]
        boot_ret = monthly_returns_with_fees[idx]
        boot_cpi = cpi[idx]
        boot_cash = cash_returns[idx]
        boot_cpi[0] = 0.0
        boot_cpi_mom = 1.0 + boot_cpi
        cum_cpi = boot_cpi_mom.cumprod()
        _simulate_accumulation_path(
            res[s],
            boot_ret,
            boot_cpi_mom,
            cum_cpi,
            boot_cash,
            dca_duration,
            dca_interval,
            strategy_horizon,
            initial_portfolio_value,
            initial_monthly_amount,
            adjust_monthly_investment_for_inflation,
            variable_transaction_fees,
            fixed_transaction_fees,
            adjust_portfolio_value_for_inflation,
        )
    return res


@njit(
    float64[:, :](
        float64[:],
        float64[:],
        int64[:, :],
        int64,
        int64,
        int64,
        float64,
        float64,
        float64,
        float64,
        float64,
        bool_,
        bool_,
    )
)
def simulate_bootstrap_withdrawal(
    monthly_returns: np.ndarray,
    cpi: np.ndarray,
    bootstrap_indices: np.ndarray,
    coast_duration: int,
    strategy_horizon: int,
    withdrawal_interval: int,
    initial_portfolio_value: float,
    initial_monthly_withdrawal: float,
    variable_transaction_fees: float,
    fixed_transaction_fees: float,
    annualised_holding_fees: float,
    adjust_withdrawals_for_inflation: bool,
    adjust_portfolio_value_for_inflation: bool,
) -> np.ndarray:
    num_samples = bootstrap_indices.shape[0]
    res = np.zeros((num_samples, strategy_horizon + 1))
    monthly_returns_with_fees = (1.0 + monthly_returns) * (
        1.0 - annualised_holding_fees
    ) ** (1.0 / 12.0)
    for s in range(num_samples):
        idx = bootstrap_indices[s]
        boot_ret = monthly_returns_with_fees[idx]
        boot_cpi = cpi[idx]
        boot_cpi[0] = 0.0
        boot_cpi_mom = 1.0 + boot_cpi
        cum_cpi = boot_cpi_mom.cumprod()
        _simulate_withdrawal_path(
            res[s],
            boot_ret,
            boot_cpi_mom,
            cum_cpi,
            coast_duration,
            strategy_horizon,
            withdrawal_interval,
            initial_portfolio_value,
            initial_monthly_withdrawal,
            variable_transaction_fees,
            fixed_transaction_fees,
            adjust_withdrawals_for_inflation,
            adjust_portfolio_value_for_inflation,
        )
    return res


@njit(float64[:, :](float64[:, :]))
def compute_bootstrap_max_drawdown(portfolio_values: np.ndarray) -> np.ndarray:
    num_samples = portfolio_values.shape[0]
    num_months = portfolio_values.shape[1]
    res = np.zeros((num_samples, num_months))
    for s in range(num_samples):
        running_max = portfolio_values[s, 0]
        max_dd = 0.0
        res[s, 0] = 0.0
        for t in range(1, num_months):
            running_max = max(running_max, portfolio_values[s, t])
            dd = portfolio_values[s, t] - running_max
            max_dd = min(max_dd, dd)
            res[s, t] = max_dd
    return res
