"""Pydantic 请求/响应模型。"""

import re

from fastapi import status
from pydantic import BaseModel, Field, field_validator
from datetime import datetime
from typing import List, Optional, Literal

# 历史客户端仍可提交邮箱；省略或空白不再阻止申请提交。
# 本地部分允许 字母/数字/._%+-，域名需至少一个点分段；拒绝手机号、任意文本。
EMAIL_PATTERN = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$", re.ASCII)

from core.models import UserRole, InventoryType

# ===== 原 main.py 块: Pydantic 模型 =====
# ------------------- Pydantic模型 -------------------
class UserCreate(BaseModel):
    username: str
    password: str
    full_name: str
    warehouse_ids: List[int] = Field(default_factory=list)  # 改为列表
    role: UserRole = UserRole.VIEWER
    
    class Config:
        json_encoders = {
            UserRole: lambda v: v.value  # 确保枚举被正确序列化
        }

class UserResponse(BaseModel):
    id: int
    username: str
    full_name: str
    current_warehouse_id: Optional[int] = None
    current_warehouse_name: Optional[str] = None
    role: UserRole
    is_ldap_user: bool
    is_active: bool = True

    class Config:
        from_attributes = True

class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    role: Optional[UserRole] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None

    class Config:
        json_encoders = {
            UserRole: lambda v: v.value
        }

class WarehouseCreate(BaseModel):
    code: str
    name: str
    address: Optional[str] = ""

class WarehouseResponse(BaseModel):
    id: int
    code: str
    name: str
    address: str
    is_active: Optional[bool] = True

    class Config:
        from_attributes = True

class WarehouseUpdate(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    address: Optional[str] = None
    is_active: Optional[bool] = None

class LocationCreate(BaseModel):
    warehouse_id: int
    location_code: str
    name: str

class LocationResponse(BaseModel):
    id: int
    warehouse_id: int
    location_code: str
    name: str
    is_active: bool
    create_time: datetime

    class Config:
        from_attributes = True

class LocationUpdate(BaseModel):
    warehouse_id: Optional[int] = None
    location_code: Optional[str] = None
    name: Optional[str] = None
    is_active: Optional[bool] = None

class GoodsCreate(BaseModel):
    stock_alert_enabled: bool = False
    min_stock_quantity: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    warehouse_id: Optional[int] = None  # 旧客户端省略时使用服务端当前仓库
    barcode: str
    name: str
    spec: Optional[str] = ""
    unit: Optional[str] = "个"
    price: Optional[float] = Field(default=0.0, ge=0)

class GoodsResponse(BaseModel):
    stock_alert_enabled: bool = False
    min_stock_quantity: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    id: int
    warehouse_id: int
    barcode: str
    name: str
    spec: str
    unit: str
    price: Optional[float] = None
    create_time: datetime

    class Config:
        from_attributes = True

class GoodsUpdate(BaseModel):
    stock_alert_enabled: bool = False
    min_stock_quantity: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    barcode: Optional[str] = None
    name: Optional[str] = None
    spec: Optional[str] = None
    unit: Optional[str] = None
    price: Optional[float] = None

class InventoryCreate(BaseModel):
    goods_barcode: str  # 扫码传入条码
    location_code: str  # 扫码传入库位编码
    type: InventoryType
    quantity: float = Field(gt=0)
    remark: Optional[str] = ""

class InventoryBatchItem(BaseModel):
    """连续扫码临时列表中的一行；同一条码/库位可在后端再次汇总。"""
    goods_barcode: str = Field(..., min_length=1, max_length=100)
    location_code: str = Field(..., min_length=1, max_length=50)
    quantity: float = Field(..., gt=0)

class InventoryBatchCreate(BaseModel):
    """批量扫码确认请求。request_id 兼容无法设置自定义请求头的客户端。"""
    type: InventoryType
    warehouse_id: Optional[int] = Field(default=None, gt=0, description="当前操作仓库ID")
    items: List[InventoryBatchItem] = Field(..., min_length=1, max_length=500)
    remark: Optional[str] = Field(default="", max_length=500)
    request_id: Optional[str] = Field(default=None, min_length=1, max_length=200)

class CheckCreate(BaseModel):
    goods_barcode: str
    location_code: str
    check_quantity: float = Field(ge=0)

class StockResponse(BaseModel):
    alert_status: Literal["unmonitored", "normal", "low", "out_of_stock"] = "unmonitored"
    id: int
    warehouse_id: int
    warehouse_name: str
    goods_id: int
    goods_name: str
    goods_barcode: str
    goods_price: Optional[float] = None
    goods_spec: Optional[str] = ""
    goods_unit: Optional[str] = ""
    location_id: int
    location_code: str
    location_name: str
    quantity: float
    update_time: datetime

# 入库单相关模型
class InboundOrderItemCreate(BaseModel):
    goods_barcode: str  # 货物条码
    location_code: str  # 库位编码
    quantity: float = Field(gt=0)
    unit_price: Optional[float] = Field(default=None, ge=0)
    remark: Optional[str] = ""

class InboundOrderItemResponse(BaseModel):
    id: int
    goods_id: int
    goods_barcode: str
    goods_name: str
    location_id: int
    location_code: str
    quantity: float
    unit_price: float
    total_price: float
    remark: str
    
    class Config:
        from_attributes = True

class InboundOrderHeaderCreate(BaseModel):
    supplier: Optional[str] = ""
    remark: Optional[str] = ""

class InboundOrderHeaderResponse(BaseModel):
    id: int
    order_no: str
    warehouse_id: int
    warehouse_name: str
    supplier: str
    operator_id: int
    operator_name: str
    total_amount: float
    remark: str
    status: str
    create_time: datetime
    submit_time: Optional[datetime] = None
    complete_time: Optional[datetime] = None
    item_count: int = 0
    total_quantity: float = 0  # 明细数量合计（仪表盘按实际数量统计）
    
    class Config:
        from_attributes = True

class InboundOrderDetailResponse(InboundOrderHeaderResponse):
    items: List[InboundOrderItemResponse] = []

# 出库单相关模型
class OutboundOrderItemCreate(BaseModel):
    goods_barcode: str
    location_code: Optional[str] = ""  # 省略/为空时后端按库存自动选择（优先满足数量的库位）
    quantity: float = Field(gt=0)
    unit_price: Optional[float] = Field(default=None, ge=0)
    remark: Optional[str] = ""

class OutboundOrderItemResponse(BaseModel):
    id: int
    goods_id: int
    goods_barcode: str
    goods_name: str
    location_id: int
    location_code: str
    quantity: float
    unit_price: float
    total_price: float
    remark: str
    
    class Config:
        from_attributes = True

class OutboundOrderHeaderCreate(BaseModel):
    customer: Optional[str] = ""
    remark: Optional[str] = ""

class OutboundOrderHeaderResponse(BaseModel):
    id: int
    order_no: str
    warehouse_id: int
    warehouse_name: str
    customer: str
    operator_id: int
    operator_name: str
    total_amount: float
    remark: str
    status: str
    create_time: datetime
    submit_time: Optional[datetime] = None
    complete_time: Optional[datetime] = None
    item_count: int = 0
    total_quantity: float = 0  # 明细数量合计（仪表盘按实际数量统计）
    
    class Config:
        from_attributes = True

class OutboundOrderDetailResponse(OutboundOrderHeaderResponse):
    items: List[OutboundOrderItemResponse] = []

# ===== 原 main.py 块: CheckOrder 模型 A =====
# 创建盘点单请求模型
class CheckOrderCreate(BaseModel):
    warehouse_id: Optional[int] = None
    remark: Optional[str] = None

# 盘点单响应模型
class CheckOrderHeaderResponse(BaseModel):
    id: int
    order_no: str
    warehouse_id: int
    warehouse_name: str
    operator_id: int
    operator_name: str
    remark: Optional[str]
    status: str
    create_time: datetime
    start_time: Optional[datetime]
    complete_time: Optional[datetime]
    item_count: int

    class Config:
        from_attributes = True

# 盘点单明细响应模型
class CheckOrderItemResponse(BaseModel):
    id: int
    goods_id: int
    goods_name: str
    goods_barcode: str
    location_id: int
    location_code: str
    location_name: str
    check_quantity: float
    actual_quantity: float
    diff_quantity: float
    create_time: datetime

    class Config:
        from_attributes = True

# 完整盘点单响应模型（包含明细）
class CheckOrderFullResponse(BaseModel):
    header: CheckOrderHeaderResponse
    items: List[CheckOrderItemResponse]

# ===== 原 main.py 块: CheckOrderItemCreate =====
# 添加盘点明细（扫码盘点）
class CheckOrderItemCreate(BaseModel):
    header_id: int
    goods_barcode: str
    location_code: str
    check_quantity: float = Field(ge=0)

# ------------------- 申请单（免登录公共提交 + 管理端） -------------------
class RequestItemSubmit(BaseModel):
    """申请单货物行：客户端只提交 条码+数量；名称/规格/单位由后端按条码查库填充，
    不接收客户端快照字段（防伪造：真实条码配假名称、或提交不存在的条码）。"""
    barcode: str = Field(..., min_length=1, max_length=100, description="货物条码（必须存在于货物表）")
    quantity: float = Field(..., ge=1, description="数量（≥1，可含小数，如 1.5）")

class RequestItemEdit(BaseModel):
    """管理员编辑申请单明细；名称/规格/单位仍由条码对应的货物档案生成。"""
    barcode: str = Field(..., min_length=1, max_length=100)
    quantity: float = Field(..., ge=1, description="数量（≥1，可含小数，如 1.5）")

class PublicStockLookup(BaseModel):
    warehouse_id: int = Field(..., gt=0, description="启用仓库ID")
    barcodes: List[str] = Field(..., min_length=1, max_length=200, description="待查询条码（最多200条）")

    @field_validator("barcodes")
    @classmethod
    def _validate_barcodes(cls, values: List[str]) -> List[str]:
        cleaned = []
        for value in values:
            code = (value or "").strip()
            if not code:
                raise ValueError("条码不能为空")
            if len(code) > 100:
                raise ValueError("条码过长（最多100字符）")
            cleaned.append(code)
        return cleaned

class RequestSubmit(BaseModel):
    applicant_name: str = Field(..., min_length=1, max_length=100, description="申请人")
    department: Optional[Literal['行政事务部', '工程管理部', '安全管理部', '生产技术部', '质量管理', '综合管理部']] = Field(None, description="部门（可选，固定六个选项）")
    contact: str = Field("", max_length=200, description="历史客户端邮箱（可选，新申请页不再填写）")
    category: Optional[str] = Field(None, max_length=50, description="申请类别（已停用，可选，后端不再强校验）")
    description: str = Field(..., min_length=1, max_length=2000, description="事由描述")
    attachment_note: Optional[str] = Field(None, max_length=500, description="备注（可选）")
    # 申请仓库（可选）：通过审批时从该仓库扣减库存。
    # 不传时由后端兜底：系统恰好一个启用仓库则默认该仓；多仓且未指定则审批时拒绝扣减。
    warehouse_id: Optional[int] = Field(None, gt=0, description="申请仓库ID（可选，通过审批时从该仓库扣库存）")
    # 相关货物（可选，可多行）：每行 条码+数量，名称/规格/单位由后端查库快照
    items: List[RequestItemSubmit] = Field(default_factory=list, max_length=200, description="相关货物明细（可选，每行条码+数量）")

    @field_validator("department", mode="before")
    @classmethod
    def _normalize_department(cls, v):
        return (v.strip() or None) if isinstance(v, str) else v

    @field_validator("contact")
    @classmethod
    def _contact_must_be_email(cls, v: str) -> str:
        v = v.strip()
        if v and not EMAIL_PATTERN.match(v):
            raise ValueError("邮箱格式不正确（示例：zhangsan@example.com）")
        return v

class RequestItemResponse(BaseModel):
    id: Optional[int] = None
    barcode: str
    name: Optional[str] = None
    spec: Optional[str] = None
    unit: Optional[str] = None
    quantity: float

    class Config:
        from_attributes = True

class RequestResponse(BaseModel):
    id: int
    reference: Optional[str] = None
    applicant_name: str
    department: Optional[str] = None
    contact: str
    category: Optional[str] = None
    description: str
    attachment_note: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None
    items: List[RequestItemResponse] = Field(default_factory=list)
    status: str
    handler_name: Optional[str] = None
    handle_time: Optional[datetime] = None
    outbound_order_no: Optional[str] = None
    create_time: datetime
    update_time: Optional[datetime] = None

    class Config:
        from_attributes = True

class RequestArchiveResponse(BaseModel):
    id: int
    reference: Optional[str] = None
    original_id: int
    applicant_name: str
    department: Optional[str] = None
    contact: str
    category: Optional[str] = None
    description: str
    attachment_note: Optional[str] = None
    warehouse_id: Optional[int] = None
    warehouse_name: Optional[str] = None
    items: List[RequestItemResponse] = Field(default_factory=list)
    status: str
    handler_name: Optional[str] = None
    handle_time: Optional[datetime] = None
    outbound_order_no: Optional[str] = None
    create_time: datetime
    update_time: Optional[datetime] = None
    archived_at: Optional[datetime] = None
    archive_batch: Optional[str] = None

    class Config:
        from_attributes = True

class RequestStatusUpdate(BaseModel):
    status: str = Field(..., description="approved 或 rejected")
