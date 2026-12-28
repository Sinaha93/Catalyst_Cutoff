"""Local endpoints for reviewing and running a single ERP correction."""
from datetime import date

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.application.erp_corrections import ERPCorrections
from backend.domain.errors import WorkflowError
from backend.application.imports import MAX_BYTES


class LotIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    receipt: str = Field(pattern=r"^\d{8}\w{1,12}$")
    line: str = Field(pattern=r"^\d{1,5}$")
    lot: str = Field(min_length=1, max_length=45, pattern=r"^[\w-]+$")
    lot_date: str

    @field_validator("lot_date")
    @classmethod
    def validate_day(cls, value):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("날짜는 YYYY-MM-DD 형식으로 입력해 주세요.")
        return value


class LotInput(LotIdentity):
    production_date: str
    returnable: int = Field(ge=1, le=999999)

    @field_validator("production_date")
    @classmethod
    def validate_production_day(cls, value):
        return LotIdentity.validate_day(value)


class CheckLotInput(LotIdentity):
    source_code: str = Field(pattern=r"^\d{1,12}$")


class TransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    selection_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    source_name: str = Field(min_length=1, max_length=100)
    destination_name: str = Field(min_length=1, max_length=100)
    source_code: str = Field(pattern=r"^\d{1,12}$")
    destination_code: str = Field(pattern=r"^\d{1,12}$")
    operator: str = Field(min_length=1, max_length=50)
    lots: list[LotInput] = Field(min_length=1, max_length=30)


class ConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    url: str = Field(min_length=9, max_length=250)


class ExecuteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reviewed: TransferInput
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")


class RouteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=1, max_length=100)
    destination: str = Field(min_length=1, max_length=100)
    quantity: int = Field(ge=1, le=999999)


class CompareInput(BaseModel):
    inputs: dict[str,str]
    refresh: bool=False
    current_id: str=''


class SourceInput(BaseModel):
    model_config = ConfigDict(strict=True)
    source_id: str


class HoldInput(SourceInput):
    allocation: dict[str,int]
    confirm_extra: bool = False


class RecoveryInput(BaseModel):
    action: str = Field(pattern='^(inspect|link|cancel|close)$')
    document: str = Field(default='',max_length=140)


def register_erp_corrections(app, store, move_list=False):
    if move_list:
        from backend.application.erp_move_list import ERPMoveList
        service = ERPMoveList(store)

        @app.post("/api/months/{month}/erp-corrections/files/{role}")
        async def stage(month:str, role:str, filename:str, request:Request, um_final:bool=False):
            content=bytearray()
            async for chunk in request.stream():
                if len(content)+len(chunk)>MAX_BYTES:
                    raise WorkflowError('ERP_UPLOAD_TOO_LARGE','엑셀 한 개당 16MB까지 등록할 수 있습니다.',413)
                content.extend(chunk)
            return await run_in_threadpool(service.stage,month,role,filename,bytes(content),um_final=um_final)

        @app.post("/api/months/{month}/erp-corrections/build")
        def build(month:str, body:CompareInput):
            with service.operation(month):
                return service.build(month,body.inputs,body.refresh,body.current_id)

        @app.post("/api/months/{month}/erp-corrections/{part}/retain")
        def retain(month:str,part:str,body:HoldInput):
            with service.operation(month,part):
                return service.retain(month,part,body.source_id,body.allocation,confirm_extra=body.confirm_extra)

        @app.post("/api/months/{month}/erp-corrections/{part}/reset-retained")
        def reset_retained(month:str,part:str,body:SourceInput):
            with service.operation(month,part):
                return service.reset_retained(month,part,body.source_id)

        @app.post("/api/months/{month}/erp-corrections/{part}/refresh")
        def refresh(month:str,part:str):
            with service.operation(month,part,'verify'):
                return service.refresh_part(month,part)

        @app.post("/api/months/{month}/erp-corrections/{part}/recommend")
        def recommend(month:str,part:str,source_id:str):
            with service.operation(month,part,'preflight'):
                return service.recommend(month,part,source_id)

        @app.post("/api/months/{month}/erp-corrections/{part}/route")
        def set_route(month: str, part: str, body: RouteInput):
            with service.operation(month,part):
                return service.set_route(month, part, (body.source, body.destination, body.quantity))

        @app.delete("/api/months/{month}/erp-corrections/{part}/route")
        def clear_route(month: str, part: str):
            with service.operation(month,part):
                return service.set_route(month, part, None)
    else:
        service = ERPCorrections(store)

    def validate(body):
        if body.source_code == body.destination_code:
            raise WorkflowError("ERP_SAME_CODE", "변경 전후 ERP 거래처 번호가 같을 수 없습니다.")
        if len({(x.receipt, x.lot) for x in body.lots}) != len(body.lots):
            raise WorkflowError("ERP_DUPLICATE_LOT", "같은 원입고 전표와 로트를 중복 입력했습니다.")

    @app.get("/api/erp-corrections/progress")
    def progress():
        return service.progress

    @app.post("/api/months/{month}/erp-corrections/history/{work_id}/verify")
    def verify(month:str,work_id:str,body:RecoveryInput):
        with service.operation(month,stage='verify'):
            return service.recover(month,work_id,body.action,body.document)

    @app.get("/api/erp-corrections/connection")
    def connection():
        return {"configured": bool(service.connection_url())}

    @app.post("/api/erp-corrections/connection")
    def set_connection(body: ConnectionInput):
        with service.operation():
            return service.set_connection(body.url)

    @app.get("/api/months/{month}/erp-corrections")
    def compare(month: str):
        return service.compare(month)

    @app.post("/api/months/{month}/erp-corrections/latest")
    async def latest(month: str, filename: str, request: Request):
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_BYTES:
                raise WorkflowError("ERP_UPLOAD_TOO_LARGE", "ERP 엑셀은 16MB까지 등록할 수 있습니다.", 413)
            payload.extend(chunk)
        with service.operation(month):
            return await run_in_threadpool(service.import_latest, month, filename, bytes(payload))

    @app.post("/api/months/{month}/erp-corrections/{part}/source-lots")
    def source_lots(month: str, part: str, with_details: bool=False):
        with service.operation(month,part,'preflight'):
            return service.source_lots(month, part, with_details)

    @app.post("/api/months/{month}/erp-corrections/{part}/check-lot")
    def check_lot(month: str, part: str, body: CheckLotInput):
        with service.operation(month,part,'preflight'):
            return service.check_lot(month, part, body.model_dump())

    @app.post("/api/months/{month}/erp-corrections/{part}/preview")
    def preview(month: str, part: str, body: TransferInput):
        validate(body)
        try:
            return service.preview(month, part, body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise WorkflowError("ERP_INPUT_INVALID", str(exc)) from exc

    @app.post("/api/months/{month}/erp-corrections/{part}/execute")
    def execute(month: str, part: str, body: ExecuteInput):
        validate(body.reviewed)
        with service.operation(month,part,'preflight'):
            return service.execute(month, part, body.reviewed.model_dump(exclude_none=True), body.fingerprint)

    @app.get("/api/months/{month}/erp-corrections/history")
    def history(month: str):
        return service.history(month)

    @app.post("/api/months/{month}/erp-corrections/history/{work_id}/resume")
    def resume(month: str, work_id: str):
        with service.operation(month,'','preflight'):
            return service.resume(month, work_id)

    return service
