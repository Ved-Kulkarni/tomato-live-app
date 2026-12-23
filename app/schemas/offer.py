from pydantic import BaseModel


class RiderOfferItem(BaseModel):
    offer_id: str
    order_id: str


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferItem]


class AcceptOfferResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
