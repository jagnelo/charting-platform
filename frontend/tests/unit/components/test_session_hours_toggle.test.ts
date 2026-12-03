import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import SessionHoursToggle from '@/components/chart/SessionHoursToggle.vue'

describe('SessionHoursToggle', () => {
  it('renders nothing when sessions are unavailable (daily or no calendar)', () => {
    const wrapper = mount(SessionHoursToggle, { props: { modelValue: 'regular', available: false } })
    expect(wrapper.find('select').exists()).toBe(false)
  })
  it('exposes an accessible Session hours control and emits the chosen mode', async () => {
    const wrapper = mount(SessionHoursToggle, { props: { modelValue: 'regular', available: true } })
    const select = wrapper.get('select')
    expect(select.attributes('aria-label')).toBe('Session hours')
    expect(select.findAll('option').map(o => o.text())).toEqual(['Regular hours', 'Extended hours'])
    await select.setValue('extended')
    expect(wrapper.emitted('update:modelValue')).toEqual([['extended']])
  })
})
