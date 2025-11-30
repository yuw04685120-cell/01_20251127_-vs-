from numpy import put
from vnpy.trader.constant import Interval
from vnpy.trader.utility import ArrayManager, BarGenerator, load_json, save_json
from vnpy.trader.object import TickData, BarData,Exchange
import os
import re
import json
from elite_optionstrategy import (
    StrategyTemplate,
    Variable,
    Parameter,
    PortfolioData,
    ChainData,
    OptionData,
    OptionBarGenerator
)
from datetime import datetime, timedelta

class BuyOptionStrategy(StrategyTemplate):
    """基于均线信号买入期权的策略"""

    author: str = "用Python的交易员"
    option_portfolio: str = Parameter("cu_o")             # 期权产品代码
    underlying_symbol: str = Parameter("cu00.SHFE")      # 标的合约代码
    fast_window: int = Parameter(20)                    # 快速均线周期
    slow_window: int = Parameter(70)                   # 慢速均线周期
    risk_level: int = Parameter(36)                     # 开仓风险度
    
    # fixed_size: int = Parameter(1)                      # 交易的手数
    percent_add: float = Parameter(0.02)                # 委托超价比例
    otm_level: int = Parameter(0)                        # 做空期权档位
    leg1_ratio: int = Parameter(4)                        # 顺势腿的比例
    leg2_ratio: int = Parameter(1)                       # 逆势腿的比例
    # chain_month_level = Parameter(0) 
    bars_mins = Parameter(0) 
    rolling_days: int = Parameter(1) 
    # is_backtest: bool = Parameter(True)  
    
    ma_signal: int = Variable(0)                        # 当前信号多空
    trading_size: int = Variable(1) 
    atm_strike = Variable(0)  # 平值期权行权价                    # 当前交易数量
    target_strike: int = Variable(0)
    switched_to_next_month: bool = Variable(False) 
    original_front_expiry: datetime = Variable(None)    # 保存原始当月到期日
    # 信号翻转后的待开仓标记与截止时间（用于限时自动重试）
    pending_open: bool = Variable(False)

    # last_execute_time: datetime = Variable(None)
    # min_execute_interval: int = Parameter(180)
    
    


    def on_init(self):
        """策略初始化"""
        self.write_log("策略初始化")

        # K线截面合成器
        self.obg: OptionBarGenerator = OptionBarGenerator(self.on_bars)
        # 订阅行情
        self.subscribe_options(self.option_portfolio)
        self.subscribe_data(self.underlying_symbol)

        # 标的信号对象
        self.factor = MaFactor(
            self.underlying_symbol,
            self.fast_window,
            self.slow_window,
            self.bars_mins
        )
        # 加载标的历史数据初始化
        bars = self.load_bars(self.underlying_symbol, 30, Interval.MINUTE)
        for bar in bars:
            self.factor.update_bar(bar)
        # 缓存文件名称
        self.data_filename: str = f"{self.name}_data.json"
        # self.signals_history = []  # 存储每个bar的信号历史

    def on_start(self):
        """策略启动"""
        self.write_log("策略启动")
        data: dict = load_json(self.data_filename)
        self.ma_signal = data.get("ma_signal", 0)
        self.switched_to_next_month = data.get("switched_to_next_month", False)
        # 添加 pending_open 的读取
        self.pending_open = data.get("pending_open", False)
        # 尝试加载原始当月到期日
        if "original_front_expiry" in data and data["original_front_expiry"]:
            try:
                date_str = data["original_front_expiry"]
                self.original_front_expiry = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
                self.write_log(f"加载原始当月到期日: {self.original_front_expiry}")
            except (ValueError, TypeError) as e:
                self.write_log(f"加载原始当月到期日失败: {e}")
                self.original_front_expiry = None
        else:
            self.original_front_expiry = None
            self.write_log("未找到原始当月到期日记录")

    def on_stop(self):
        """策略停止"""
        self.write_log("策略停止")
        expiry_str = None
        if self.original_front_expiry:
            expiry_str = self.original_front_expiry.strftime("%Y-%m-%d %H:%M:%S")
            
        data: dict = {
            "ma_signal": self.ma_signal,
            "switched_to_next_month": self.switched_to_next_month,
            "original_front_expiry": expiry_str,
            # 添加 pending_open 的保存
            "pending_open": self.pending_open
        }
        save_json(self.data_filename, data)

    def check_position_alignment(self) -> bool:
        """
        检查当前持仓是否与目标对齐
        返回True表示所有目标腿都已对齐，可以结束pending_open状态
        """
        if not self.target_data:
            return True
            
        # 获取当前持仓
        current_positions = {}
        for vt_symbol, target_qty in self.target_data.items():
            # 获取当前持仓量
            # position = self.pos_data(vt_symbol)
            position = self.pos_data[vt_symbol]
            current_qty = position if position else 0
            current_positions[vt_symbol] = current_qty
            
            print(f"now:{self.current_time}，检查对齐: {vt_symbol} 目标={target_qty}, 当前持仓={current_qty}")
            
            # 检查是否对齐（考虑方向）
            if target_qty > 0:  # 目标做多
                if current_qty < target_qty:
                    return False
            elif target_qty < 0:  # 目标做空
                if current_qty > target_qty:  # current_qty是负数，target_qty也是负数
                    return False
            else:  # 目标为0
                if current_qty != 0:
                    return False
                    
        # 所有腿都已对齐
        print(f"now:{self.current_time},所有目标腿已对齐，target_data:{self.target_data} ,pos_data:{self.pos_data} 并结束pending_open")
        # self.clear_targets()
        return True

    def validate_and_adjust_target_strike(self, front_chain, ma_signal: int) -> bool:
        """
        验证并调整目标平值期权，确保与当前平值期权一致
        
        Args:
            front_chain: 期权链对象
            ma_signal: 当前均线信号
            
        Returns:
            bool: True表示目标已调整且与平值一致，False表示调整失败
        """
        if not self.target_data:
            return False
        
        # 在函数内部获取当前平值
        front_chain.calculate_atm()
        current_atm_strike = front_chain.atm_strike
        
        # 获取正则表达式模式
        if front_chain.exchange == Exchange.DCE or front_chain.exchange == Exchange.CFFEX:
            pattern = r'[CP]-(\d+)'
        elif front_chain.exchange == Exchange.SHFE or front_chain.exchange == Exchange.CZCE:
            pattern = r'[CP](\d+)'
        else:
            self.write_log("未知的交易所类型，无法解析期权行权价")
            return False
        
        # 提取当前目标平值
        try:
            if ma_signal >0:
                self.target_strike = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))-100
            if ma_signal <0:
                self.target_strike  = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))+100
        except (AttributeError, ValueError, StopIteration):
            self.write_log("无法从target_data中提取行权价")
            return False
        
        self.write_log(f"当前目标平值: {self.target_strike}, 当前平值: {current_atm_strike}")
        
        # 如果目标平值与当前平值不一致，需要重新调整
        if self.target_strike != current_atm_strike:
            self.write_log(f'目标平值{self.target_strike}与当前平值{current_atm_strike}不一致，重新调整目标')
            
            # 清除当前目标
            self.clear_targets()
            
            # 获取期权合约
            if ma_signal >0 :
                call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level+1)
                put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level-1)
            if ma_signal<0:
                call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level-1)
                put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level+1)
            
            if not call_option or not put_option:
                self.write_log("无法获取平值期权合约，调整失败")
                return False
            
            # 根据信号重新设置目标
            if ma_signal > 0:  # 多头信号
                self.set_target(put_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                self.set_target(call_option.vt_symbol, -self.trading_size * self.leg2_ratio)
            elif ma_signal < 0:  # 空头信号
                self.set_target(call_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                self.set_target(put_option.vt_symbol, -self.trading_size * self.leg2_ratio)
            else:
                self.write_log("信号为0，无法设置目标")
                return False
            
            # 重新计算target_strike
            if self.target_data:
                try:
                    if ma_signal >0:
                        self.target_strike = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))-100
                    if ma_signal <0:
                        self.target_strike  = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))+100
                    self.write_log(f'重新设置后目标平值: {self.target_strike}, 当前平值: {current_atm_strike}')
                    
                    # 再次验证是否一致
                    if self.target_strike == current_atm_strike:
                        self.write_log("目标平值调整成功，与当前平值一致")
                        # 更新self.atm_strike
                        self.atm_strike = current_atm_strike
                        return True
                    else:
                        self.write_log("目标平值调整后仍不一致，可能需要重新获取期权链")
                        return False
                except (AttributeError, ValueError, StopIteration):
                    self.write_log("重新设置后无法提取行权价")
                    return False
            else:
                self.write_log("重新设置后target_data为空")
                return False
        else:
            self.write_log("目标平值与当前平值一致，无需调整")
            return True

    def get_target_strike_from_data(self, front_chain) -> int:
        """
        从target_data中提取目标平值
        
        Args:
            front_chain: 期权链对象
            
        Returns:
            int: 目标平值，如果提取失败返回None
        """
        if not self.target_data:
            return None
            
        # 获取正则表达式模式
        if front_chain.exchange == Exchange.DCE or front_chain.exchange == Exchange.CFFEX:
            pattern = r'[CP]-(\d+)'
        elif front_chain.exchange == Exchange.SHFE or front_chain.exchange == Exchange.CZCE:
            pattern = r'[CP](\d+)'
        else:
            return None
        
        try:
            return int(re.search(pattern, next(iter(self.target_data.keys()))).group(1)) if self.target_data else None
        except (AttributeError, ValueError, StopIteration):
            return None

    def on_tick(self, tick: TickData):
        """Tick推送"""
        self.obg.update_tick(tick)

    def on_bars(self, bars: dict[str, BarData]):
        # 只取一次bar时间，避免重复
        now_dt = None
        if bars:
            any_bar = next(iter(bars.values()))
            now_dt = any_bar.datetime.replace(tzinfo=None)
            # if not self.is_backtest and now_dt:
            if  now_dt:
                local_dt = datetime.now()
                time_diff = abs((local_dt - now_dt).total_seconds())
                if time_diff > 120:
                    self.write_log(f"on_bars: bar时间 {now_dt} 与本地时间 {local_dt} 差异超过2分钟({time_diff}秒)，跳过此bar。")
                    return
        self.current_time = now_dt
        if not now_dt:
            return  # 未获取到时间不予执行
        
        # 判断品种类型，商品期货（如有需要可自定义品种判断逻辑）
        # 这里假设商品期货以 SHFE, DCE, CZCE, CFFEX（股指期货）区分
        # 股指：CFFEX/I、IH、IF、IC、IM开头，其他为商品期货
        # 可以根据你的实际合约代码优化此判断
        vt_symbol = next(iter(bars.values())).vt_symbol if bars else ""
        # 检查合约代码是否为股指期货
        is_stock_index = (
            vt_symbol.startswith("IO")  or
            vt_symbol.startswith("HO") or vt_symbol.startswith("MO")
        )
        # print(f"now_dt：{now_dt},is_stock_index:{is_stock_index},vt_symbol:{vt_symbol}")
        allowed = False
        hour = now_dt.hour
        minute = now_dt.minute

        if is_stock_index:
            # 股指期货时间段：9:30~15:00
            if (hour > 9 or (hour == 9 and minute >= 30)) and (hour < 15 or (hour == 15 and minute == 0)):
                allowed = True
        else:
            # 商品期货时间段
            # 上午9:00 ~ 15:00
            if (hour > 9 or (hour == 9 and minute >= 0)) and (hour < 15 or (hour == 15 and minute == 0)):
                allowed = True
            # 晚上21:00 ~ 23:59
            elif (hour > 21 and hour < 24) or (hour == 21 and minute >= 0):
                allowed = True
            # 次日0:00 ~ 1:59
            elif hour >= 0 and hour < 2:
                allowed = True

        if not allowed:
            return  # 不在允许的时间段，不执行后续逻辑
        
        self.write_log(f"on_bars时间判断: 当前时间: {now_dt},allowed: {allowed}")

        """K线推送"""
        underlying_bar: BarData = bars.pop(self.underlying_symbol, None)
        
        if underlying_bar:
            self.factor.update_bar(underlying_bar)
            
        # 获取期权组合对象
        portfolio: PortfolioData = self.get_portfolio(self.option_portfolio)
        
        # 标记是否切换到次月期权的变量
        is_switching_to_next_month = False
        # 默认交易当月期权链
        chain_level: int = 0
        now = None
        
        # 检查是否已切换到次月期权链
        if self.switched_to_next_month:
            chain_level = 1
        
        # 获取当前时间
        for bar in bars.values():
            now = bar.datetime.replace(tzinfo=None)  # 移除时区
            break
            
        if now:
            # 获取当月和次月期权链
            front_chain = portfolio.get_chain_by_level(0)
            next_chain = portfolio.get_chain_by_level(1)

            # 获取当月和次月的到期时间
            front_expiry = None
            next_expiry = None
            
            if front_chain:
                # 合并calls和puts
                options = {}
                if hasattr(front_chain, 'calls') and front_chain.calls:
                    options.update(front_chain.calls)
                if hasattr(front_chain, 'puts') and front_chain.puts:
                    options.update(front_chain.puts)
                
                if options:
                    for option in options.values():
                        if option and option.contract and option.contract.option_expiry:
                            front_expiry = option.contract.option_expiry
                            break
                        
            if next_chain:
                # 合并calls和puts
                options = {}
                if hasattr(next_chain, 'calls') and next_chain.calls:
                    options.update(next_chain.calls)
                if hasattr(next_chain, 'puts') and next_chain.puts:
                    options.update(next_chain.puts)
                
                if options:
                    for option in options.values():
                        if option and option.contract and option.contract.option_expiry:
                            next_expiry = option.contract.option_expiry
                            break
                        
            if front_expiry and isinstance(front_expiry, datetime):
                if front_expiry + timedelta(days=1) < now:
                    self.write_log(f'front_expiry + timedelta(days=1):{front_expiry + timedelta(days=1)},now:{now}')
                    self.write_log("front_expiry + 1天 已经小于当前 now 时间，后续代码不执行")
                    return
                # else:
                #     self.write_log(f'front_expiry + timedelta(days=1):{front_expiry + timedelta(days=1)},now:{now}')
                #     self.write_log(f'front_expiry + timedelta(days=1):{type(front_expiry + timedelta(days=1))},now:{now}')
                #     self.write_log(f'else——front_expiry + timedelta(days=1):{front_expiry + timedelta(days=1)},now:{now}')
            self.write_log(f'front_expiry:{front_expiry};next_expiry:{next_expiry};now:{now};chain_level:{chain_level}')

            # 根据到期时间决定使用哪个期权链
            if self.switched_to_next_month:
                # 检查当月期权是否已到期
                check_expiry = self.original_front_expiry if self.original_front_expiry else front_expiry
                
                # 确保check_expiry是datetime类型
                if check_expiry and isinstance(check_expiry, datetime):
                    self.write_log(f'检查到期: 使用原始当月到期日 {check_expiry}, '
                                  f'当前时间 {now}')
                    
                    if check_expiry <= now-timedelta(days=1):
                        # 当月期权已到期，检查是否需要使用新的当月链（原次月链变为新当月链）
                        self.write_log(f"检测到期权已到期: {check_expiry} <= {now-timedelta(days=1)}")
                        self.switched_to_next_month = False
                        chain_level = 0
                        self.original_front_expiry = None
                        self.write_log("当月期权已到期，重置为使用新的当月期权链")
                else:
                    self.write_log(f"无效的到期日: {check_expiry}, 类型: {type(check_expiry)}")
                    # 如果无效，重置为不使用switched_to_next_month
                    self.switched_to_next_month = False
                    chain_level = 0
                    self.original_front_expiry = None
                    

                    
            # 检查是否需要提前切换到次月
            elif front_expiry:
                # 确保front_expiry是datetime类型
                if isinstance(front_expiry, datetime):
                    time_left = front_expiry + timedelta(days=1) - now
                    self.write_log(f'time_left:{time_left},self.rolling_days:{self.rolling_days}')
                    
                    if time_left.days < self.rolling_days and not self.switched_to_next_month:
                        self.write_log(f'距离当月到期仅剩{time_left.days}天，'
                                      f'小于等于设定的{self.rolling_days}天')
                        chain_level = 1
                        self.switched_to_next_month = True
                        self.original_front_expiry = front_expiry  # 保存原始当月到期日
                        self.write_log(f"保存原始当月到期日: {self.original_front_expiry}")
                        self.ma_signal = 0
                        self.clear_targets()
                        self.write_log("切换到交易次月期权链")
                        is_switching_to_next_month = True  # 标记此次为切换到次月期权
                else:
                    self.write_log(f"无效的到期日front_expiry: {front_expiry}, "
                                  f"类型: {type(front_expiry)}")
        
        # 更新最新期权价格到组合
        price_data: dict[str, float] = {}
        for bar in bars.values():
            price_data[bar.vt_symbol] = bar.close_price

        portfolio.update_price(price_data)

        # 获取当月期权链
        front_chain = portfolio.get_chain_by_level(chain_level)
        if not front_chain:
            self.write_log("无法获取当月期权链，请检查是否正确添加了期权合约")
            return
                # # 计算平值期权
        front_chain.calculate_atm()
        self.atm_strike = front_chain.atm_strike
        # 获取当前均线多空信号
        ma_signal: int = self.factor.get_signal()
        # 记录前一根/更新前信号，用于判断是否为当根翻转
        prev_signal: int = self.ma_signal
  
        # 如果均线多头排列，且尚未做多
        if ma_signal > 0 and self.ma_signal <= 0:
            self.clear_targets()
            call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level+1)
            put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level-1)
            
            if call_option is None:
                self.write_log("未找到平值 Call 期权，跳过本次开仓")
                return
            if put_option is None:
                self.write_log("未找到平值 Put 期权，跳过本次开仓")
                return

            if call_option and put_option:
                atr_value: float = self.factor.get_atr()
                if atr_value:
                    self.trading_size = int(self.risk_level / atr_value)
                    self.trading_size = min(max(self.trading_size, 1),25)
                else:
                    self.trading_size = 1
                if self.trading_size>1:
                    self.trading_size=1

                self.set_target(put_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                self.set_target(call_option.vt_symbol, -self.trading_size * self.leg2_ratio)
                # target平值检验
                if front_chain.exchange == Exchange.DCE or front_chain.exchange == Exchange.CFFEX:
                    pattern = r'[CP]-(\d+)'
                elif front_chain.exchange == Exchange.SHFE or front_chain.exchange ==Exchange.CZCE:
                    pattern = r'[CP](\d+)'
                # # print(f"当前目标: {int(re.search(pattern, next(iter(self.target_data.keys()))).group(1)) if self.target_data else None}, 平值期权: {self.atm_strike}")
                self.target_strike = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))-100 if self.target_data else None
                self.write_log(f"下单时目标平值: {int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))-100 if self.target_data else None}, 平值: {self.atm_strike}")
                if self.target_strike != self.atm_strike:
                    self.clear_targets()
                    call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level-1)
                    put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level+1)
                    if ma_signal>0:
                        self.set_target(put_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                        self.set_target(call_option.vt_symbol, -self.trading_size * self.leg2_ratio)
                
            
        # 如果均线空头排列，且尚未做空
        elif ma_signal < 0 and self.ma_signal >= 0:
            self.clear_targets()
            call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level-1)
            put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level+1)
            
            if call_option is None:
                self.write_log("未找到平值 Call 期权，跳过本次开仓")
                return
            if put_option is None:
                self.write_log("未找到平值 Put 期权，跳过本次开仓")
                return

            if call_option and put_option:
                atr_value: float = self.factor.get_atr()
                if atr_value:
                    self.trading_size = int(self.risk_level / atr_value)
                    self.trading_size = min(max(self.trading_size, 1),25)
                else:
                    self.trading_size = 1
                if self.trading_size>1:
                    self.trading_size=1

                self.set_target(call_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                self.set_target(put_option.vt_symbol, -self.trading_size * self.leg2_ratio)
                # target平值检验
                if front_chain.exchange == Exchange.DCE or front_chain.exchange == Exchange.CFFEX:
                    pattern = r'[CP]-(\d+)'
                elif front_chain.exchange == Exchange.SHFE or front_chain.exchange ==Exchange.CZCE:
                    pattern = r'[CP](\d+)'
                # # print(f"当前目标: {int(re.search(pattern, next(iter(self.target_data.keys()))).group(1)) if self.target_data else None}, 平值期权: {self.atm_strike}")
                self.target_strike = int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))+100 if self.target_data else None
                self.write_log(f"下单时目标平值: {int(re.search(pattern, next(iter(self.target_data.keys()))).group(1))+100 if self.target_data else None}, 平值: {self.atm_strike}")
                if self.target_strike != self.atm_strike:
                    self.clear_targets()
                    call_option = front_chain.get_option_by_level(cp=1, level=self.otm_level-1)
                    put_option = front_chain.get_option_by_level(cp=-1, level=self.otm_level+1)
                    if  ma_signal<0:
                        self.set_target(call_option.vt_symbol, -self.trading_size * self.leg1_ratio)
                        self.set_target(put_option.vt_symbol, -self.trading_size * self.leg2_ratio)

        
        # 仅当当根出现信号翻转，且非切月当根，且平值一致且已有目标时执行兜底下单
        flipped_long: bool = (ma_signal > 0 and prev_signal <= 0)
        flipped_short: bool = (ma_signal < 0 and prev_signal >= 0)
        if (flipped_long or flipped_short) and (not is_switching_to_next_month):
            if self.target_strike == self.atm_strike and self.target_data:
                self.write_log(f'信号反转开仓:{self.current_time},ma_signal:{ma_signal} ,prev_signal:{prev_signal}')
                # self.execute_trading(price_data, self.percent_add)
            # 翻转当根：开启待开仓（不设置截止时间），直到目标达成或被重置
            self.pending_open = True

        # 持续重试：非切月当根且处于待开仓状态时，只要目标存在且平值一致就执行
        if (not is_switching_to_next_month) and self.pending_open:
            # 使用仓位对齐判定作为完成判据
            print(f"self.target_strike:{self.target_strike},self.atm_strike:{self.atm_strike},self.target_data:{self.target_data}") 
            if self.check_position_alignment():
                self.pending_open = False
                self.ma_signal = ma_signal
                return
            elif self.target_strike == self.atm_strike and self.target_data:
                self.execute_trading(price_data, self.percent_add)
                # 使用抽象函数重新调整目标
            elif self.target_strike != self.atm_strike and self.target_data:
                if self.validate_and_adjust_target_strike(front_chain, ma_signal):
                    self.write_log(f'now:{self.current_time},目标平值已调整，准备执行兜底下单')
                    self.execute_trading(price_data, self.percent_add)

        current_target_strike = self.get_target_strike_from_data(front_chain)
        if current_target_strike:
            if ma_signal >0:
                current_target_strike -=100
            if ma_signal <0:
                current_target_strike +=100
        self.write_log(f"当前目标平值: {current_target_strike}, bar_平值: {self.atm_strike}")
        self.write_log(f'self_ma_signal:{self.ma_signal} ;ma_signal:{ma_signal}')


        # 只在非切换到次月期权时更新ma_signal值
        if not is_switching_to_next_month:
            self.ma_signal = ma_signal
        # 推送UI事件更新
        self.put_event()

class MaFactor:
    """标的物均线因子（基于均线输出多空信号）"""

    def __init__(
        self,
        vt_symbol: str,
        fast_window: int,
        slow_window: int,
        bars_mins
    ) -> None:
        """构造函数"""
        self.vt_symbol: str = vt_symbol
        self.fast_window: int = fast_window
        self.slow_window: int = slow_window
        self.bars_mins = bars_mins
        
        # self.bg: BarGenerator = BarGenerator(self.update_bar, self.bars_mins, self.update_window_bar)
        self.bg: BarGenerator = CounterBarGenerator(self.update_bar, self.bars_mins, self.update_window_bar)
        
        self.am: ArrayManager = ArrayManager(slow_window + 10)

        self.signal: int = 0

    def update_tick(self, tick: TickData) -> None:
        """Tick更新"""
        self.bg.update_tick(tick)

    def update_bar(self, bar: BarData) -> None:
        """K线更新"""
        self.bg.update_bar(bar)

    def update_window_bar(self, bar: BarData) -> None:
        """K线更新"""
        self.am.update_bar(bar)
        if not self.am.inited:
            return
        # self.write_log(f'bar_records:{bar.datetime}_{bar}')
        # print(f'bar_records:{bar.datetime}_{bar}')
        # 计算均线
        self.fast_ma = self.am.sma(self.fast_window)
        self.slow_ma = self.am.sma(self.slow_window)

        # 判断信号
        if self.fast_ma > self.slow_ma:
            self.signal = 1
        elif self.fast_ma < self.slow_ma:
            self.signal = -1
        else:
            self.signal = 0

    def get_signal(self) -> int:
        """获取当前多空信号"""
        return self.signal
    
    def get_atr(self) -> float:
        """获取ATR风险度"""
        if self.am.inited:
            return self.am.atr(self.fast_window)
        else:
            return 0


class CounterBarGenerator(BarGenerator):
    def __init__(self, on_bar, window=0, on_window_bar=None, interval=Interval.MINUTE, daily_end=None):
        super().__init__(on_bar, window, on_window_bar, interval, daily_end)
        self.bar_count = 0
    
    def update_bar_minute_window(self, bar: BarData) -> None:
        # 如果未初始化，创建窗口K线对象
        if not self.window_bar:
            dt: datetime = bar.datetime.replace(second=0, microsecond=0)
            self.window_bar = BarData(
                symbol=bar.symbol,
                exchange=bar.exchange,
                datetime=dt,
                gateway_name=bar.gateway_name,
                open_price=bar.open_price,
                high_price=bar.high_price,
                low_price=bar.low_price
            )
            self.bar_count = 1
        else:
            self.window_bar.high_price = max(
                self.window_bar.high_price,
                bar.high_price
            )
            self.window_bar.low_price = min(
                self.window_bar.low_price,
                bar.low_price
            )
            self.bar_count += 1

        self.window_bar.close_price = bar.close_price
        self.window_bar.volume += bar.volume
        self.window_bar.turnover += bar.turnover
        self.window_bar.open_interest = bar.open_interest

        # 当收集了足够的K线或者是交易日结束时生成窗口K线
        if self.bar_count >= self.window:
            self.on_window_bar(self.window_bar)
            self.window_bar = None
            self.bar_count = 0
            