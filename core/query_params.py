from datetime import date
from rest_framework.exceptions import ValidationError


def apply_date_range(queryset, request, field):
    start = request.query_params.get('date_from')
    end = request.query_params.get('date_to')
    filters = {}
    if start:
        try:
            date.fromisoformat(start)
        except ValueError:
            raise ValidationError({'date_from': 'Invalid date format (use YYYY-MM-DD).'})
        filters[f'{field}__gte'] = start
    if end:
        try:
            date.fromisoformat(end)
        except ValueError:
            raise ValidationError({'date_to': 'Invalid date format (use YYYY-MM-DD).'})
        filters[f'{field}__lte'] = end
    return queryset.filter(**filters) if filters else queryset
