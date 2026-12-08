from marshmallow import Schema, fields


class HealthSchema(Schema):
    status = fields.Str(required=True)
    service = fields.Str(required=True)
